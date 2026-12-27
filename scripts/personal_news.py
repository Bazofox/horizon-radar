#!/usr/bin/env python3
"""Moteur d'actualité personnelle pour Horizon Radar.

Fonctionnalités :
- Collecte concurrente des flux RSS vérifiés (`data/personal_sources.json`) sur 5 piliers.
- Extraction d'images réelles (RSS `media:content` / `media:thumbnail` / `enclosure` / `<img>`,
  puis fallback léger `og:image` / `twitter:image` avec timeout strict de 3s).
- Rédaction journalistique structurée en français via Gemini (3–4 paragraphes par article).
- Mode `breaking` (toutes les 30 min) : déduplication 48h, top 60 articles (score >= 6.5),
  push direct si score >= 8.5 et isBreaking == true (max 2 par run).
- Mode `briefing` (`--slot morning|midday|evening`) : édition complète (headline, 3 highlights,
  8–12 articles couvrant les 5 piliers), historique des 21 derniers briefings + 1 push récap.
"""

from __future__ import annotations

import argparse
import asyncio
import hashlib
import html
import json
import os
import re
import sys
import time
from calendar import timegm
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple
from urllib.parse import parse_qsl, urlencode, urljoin, urlparse, urlunparse
from zoneinfo import ZoneInfo

import feedparser
import httpx
from bs4 import BeautifulSoup
from dotenv import load_dotenv
from google import genai
from google.genai import types

ROOT_DIR = Path(__file__).resolve().parent.parent
DATA_DIR = ROOT_DIR / "data"
SOURCES_PATH = DATA_DIR / "personal_sources.json"
STATE_PATH = DATA_DIR / "personal_state.json"
OUTPUT_PATH = DATA_DIR / "personal-news.json"
CONFIG_GITHUB_PATH = DATA_DIR / "config.github.json"

PARIS_TZ = ZoneInfo("Europe/Paris")

USER_AGENT = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36"
)

SLOT_LABELS: Dict[str, str] = {
    "morning": "Édition du Matin",
    "midday": "Point de Midi",
    "evening": "Bilan du Soir",
}

DEFAULT_PILLARS: Dict[str, str] = {
    "ia-tech": "IA & Tech",
    "economie": "Économie & Marchés",
    "geopolitique": "Géopolitique & Conflits",
    "france": "France & Décisions",
    "sciences-cyber": "Sciences, Espace & Cyber",
}

TRACKING_PARAMS = {
    "utm_source",
    "utm_medium",
    "utm_campaign",
    "utm_term",
    "utm_content",
    "fbclid",
    "gclid",
    "mc_cid",
    "mc_eid",
    "ref",
}

BAD_IMAGE_PATTERNS = (
    "1x1",
    "pixel",
    "spacer",
    "blank.gif",
    "tracking",
    "doubleclick",
    "feedburner.com/~",
    "gravatar.com/avatar",
    "favicon",
)


def load_env_and_model() -> Tuple[str, str]:
    load_dotenv(ROOT_DIR / ".env", override=False)
    api_key = os.getenv("GOOGLE_API_KEY", "").strip()
    if not api_key:
        raise RuntimeError("GOOGLE_API_KEY manquante (.env ou GitHub Secrets).")

    model = os.getenv("GEMINI_MODEL", "").strip()
    if not model and CONFIG_GITHUB_PATH.exists():
        try:
            cfg = json.loads(CONFIG_GITHUB_PATH.read_text(encoding="utf-8"))
            model = str(cfg.get("ai", {}).get("model", "")).strip()
        except Exception:
            model = ""
    if not model:
        model = "gemini-3.5-flash-lite"
    return api_key, model


def canonicalize_url(raw_url: str) -> str:
    url = (raw_url or "").strip()
    if not url:
        return ""
    try:
        parsed = urlparse(url)
        query = [
            (k, v)
            for k, v in parse_qsl(parsed.query, keep_blank_values=True)
            if k.lower() not in TRACKING_PARAMS
        ]
        cleaned = parsed._replace(query=urlencode(query), fragment="")
        return urlunparse(cleaned)
    except Exception:
        return url


def url_hash(url: str) -> str:
    return hashlib.sha1(canonicalize_url(url).encode("utf-8")).hexdigest()[:16]


def make_article_id(url: str, title: str) -> str:
    seed = canonicalize_url(url) or title.strip().lower()
    return "pnews-" + hashlib.sha1(seed.encode("utf-8")).hexdigest()[:12]


def strip_html(raw: str, max_chars: int = 900) -> str:
    if not raw:
        return ""
    text = BeautifulSoup(raw, "html.parser").get_text(" ", strip=True)
    text = html.unescape(text)
    text = re.sub(r"\s+", " ", text).strip()
    if len(text) > max_chars:
        text = text[: max_chars - 1].rstrip() + "…"
    return text


def is_valid_image_url(url: Optional[str]) -> bool:
    if not url:
        return False
    u = url.strip()
    if not u or u.startswith("data:") or len(u) < 12:
        return False
    if not (u.startswith("http://") or u.startswith("https://")):
        return False
    lower = u.lower()
    if any(p in lower for p in BAD_IMAGE_PATTERNS):
        return False
    if lower.endswith(".svg"):
        return False
    return True


def normalize_image_url(img_url: Optional[str], page_url: str = "") -> str:
    if not img_url:
        return ""
    u = html.unescape(img_url.strip())
    if u.startswith("//"):
        u = "https:" + u
    elif u.startswith("/") and page_url:
        u = urljoin(page_url, u)
    if u.startswith("http://"):
        # Prefer https where safe only if needed? Keep original unless broken; actually keep as-is if valid.
        pass
    return u if is_valid_image_url(u) else ""


def extract_rss_image(entry: Any, page_url: str) -> str:
    # 1. media:content (prefer largest image)
    media_content = entry.get("media_content") or []
    best_url = ""
    best_width = -1
    for m in media_content:
        u = normalize_image_url(m.get("url"), page_url)
        if not u:
            continue
        m_type = str(m.get("type", "")).lower()
        m_medium = str(m.get("medium", "")).lower()
        if m_type and not m_type.startswith("image/") and m_medium != "image":
            continue
        try:
            w = int(m.get("width") or 0)
        except (ValueError, TypeError):
            w = 0
        if w >= best_width:
            best_width = w
            best_url = u
    if best_url:
        return best_url

    # 2. media:thumbnail
    for m in entry.get("media_thumbnail") or []:
        u = normalize_image_url(m.get("url"), page_url)
        if u:
            return u

    # 3. enclosures
    for enc in entry.get("enclosures") or []:
        e_type = str(enc.get("type", "")).lower()
        href = enc.get("href") or enc.get("url")
        if e_type.startswith("image/") or (
            href and re.search(r"\.(jpe?g|png|webp|avif)(\?|$)", href, re.IGNORECASE)
        ):
            u = normalize_image_url(href, page_url)
            if u:
                return u

    # 4. links with rel=enclosure
    for link in entry.get("links") or []:
        if link.get("rel") == "enclosure" and str(link.get("type", "")).lower().startswith("image/"):
            u = normalize_image_url(link.get("href"), page_url)
            if u:
                return u

    # 5. <img> in summary or content
    html_blobs: List[str] = []
    if entry.get("summary"):
        html_blobs.append(str(entry.get("summary")))
    for c in entry.get("content") or []:
        if isinstance(c, dict) and c.get("value"):
            html_blobs.append(str(c["value"]))
    for blob in html_blobs:
        if "<img" not in blob.lower():
            continue
        soup = BeautifulSoup(blob, "html.parser")
        for img in soup.find_all("img"):
            cand = img.get("src") or img.get("data-src") or img.get("data-lazy-src")
            u = normalize_image_url(cand, page_url)
            if u:
                return u

    return ""


def parse_entry_datetime(entry: Any) -> datetime:
    for key in ("published_parsed", "updated_parsed", "created_parsed"):
        val = entry.get(key)
        if val:
            try:
                ts = timegm(val)
                return datetime.fromtimestamp(ts, tz=timezone.utc)
            except Exception:
                continue
    return datetime.now(timezone.utc)


def extract_author(entry: Any, source_name: str) -> str:
    raw = ""
    if entry.get("author"):
        raw = str(entry.get("author")).strip()
    elif entry.get("authors"):
        first = entry["authors"][0]
        if isinstance(first, dict) and first.get("name"):
            raw = str(first["name"]).strip()
    raw = re.sub(r"\s+", " ", raw)
    # Clean emails or useless strings
    if not raw or "@" in raw or len(raw) < 2 or len(raw) > 80:
        return f"Rédaction {source_name}"
    if raw.lower() in {"admin", "staff", "editor", "editorial", "newsroom", "unknown"}:
        return f"Rédaction {source_name}"
    return raw


async def fetch_single_feed(
    client: httpx.AsyncClient,
    source: Dict[str, Any],
    cutoff_utc: datetime,
) -> List[Dict[str, Any]]:
    url = source["url"]
    try:
        resp = await client.get(url, timeout=8.0)
        if resp.status_code != 200:
            print(f"[RSS] Skip {source['sourceName']} (HTTP {resp.status_code})")
            return []
    except Exception as exc:
        print(f"[RSS] Skip {source['sourceName']} ({type(exc).__name__})")
        return []

    parsed = feedparser.parse(resp.text)
    items: List[Dict[str, Any]] = []
    for entry in parsed.entries[:25]:
        link = canonicalize_url(str(entry.get("link") or ""))
        title = strip_html(str(entry.get("title") or ""), max_chars=240)
        if not link or not title:
            continue
        pub_dt = parse_entry_datetime(entry)
        if pub_dt < cutoff_utc:
            continue

        summary_raw = str(entry.get("summary") or "")
        if not summary_raw and entry.get("content"):
            first_c = entry["content"][0]
            if isinstance(first_c, dict):
                summary_raw = str(first_c.get("value") or "")
        summary = strip_html(summary_raw, max_chars=750)
        img = extract_rss_image(entry, link)
        author = extract_author(entry, source["sourceName"])

        items.append(
            {
                "url": link,
                "urlHash": url_hash(link),
                "rawTitle": title,
                "rawSummary": summary,
                "publishedAt": pub_dt.strftime("%Y-%m-%dT%H:%M:%SZ"),
                "publishedTs": pub_dt.timestamp(),
                "author": author,
                "imageUrl": img,
                "sourceName": source["sourceName"],
                "sourceShort": source["sourceShort"],
                "sourceColor": source["sourceColor"],
                "pillar": source["pillar"],
                "pillarLabel": source["pillarLabel"],
            }
        )
    return items


async def fetch_og_image(client: httpx.AsyncClient, page_url: str) -> str:
    if not page_url:
        return ""
    try:
        resp = await client.get(page_url, timeout=3.0)
        if resp.status_code != 200:
            return ""
        content_type = resp.headers.get("content-type", "").lower()
        if "html" not in content_type:
            return ""
        # Only inspect first 80KB for speed
        head_html = resp.text[:80_000]
        soup = BeautifulSoup(head_html, "html.parser")
        for prop in (
            ("property", "og:image"),
            ("property", "og:image:secure_url"),
            ("name", "twitter:image"),
            ("property", "twitter:image"),
            ("name", "twitter:image:src"),
        ):
            tag = soup.find("meta", attrs={prop[0]: prop[1]})
            if tag and tag.get("content"):
                u = normalize_image_url(str(tag.get("content")), page_url)
                if u:
                    return u
    except Exception:
        return ""
    return ""


async def enrich_missing_images(articles: List[Dict[str, Any]]) -> None:
    missing = [a for a in articles if not a.get("imageUrl") and a.get("url")]
    if not missing:
        return
    headers = {"User-Agent": USER_AGENT, "Accept": "text/html,application/xhtml+xml"}
    async with httpx.AsyncClient(follow_redirects=True, headers=headers) as client:
        tasks = [fetch_og_image(client, a["url"]) for a in missing]
        results = await asyncio.gather(*tasks, return_exceptions=True)
        for art, res in zip(missing, results):
            if isinstance(res, str) and res:
                art["imageUrl"] = res


def load_json_file(path: Path, default: Any) -> Any:
    if not path.exists():
        return default
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return default


def save_json_file(path: Path, payload: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        json.dumps(payload, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )


def prune_state(state: Dict[str, Any], now_utc: datetime) -> Dict[str, Any]:
    cutoff_48h = now_utc - timedelta(hours=48)
    cutoff_72h = now_utc - timedelta(hours=72)
    cutoff_14d = now_utc - timedelta(days=14)

    def _keep(mapping: Dict[str, str], cutoff: datetime) -> Dict[str, str]:
        out: Dict[str, str] = {}
        for k, ts_str in (mapping or {}).items():
            try:
                dt = datetime.fromisoformat(ts_str.replace("Z", "+00:00"))
                if dt >= cutoff:
                    out[k] = ts_str
            except Exception:
                continue
        return out

    return {
        "seenUrls": _keep(state.get("seenUrls", {}), cutoff_48h),
        "notifiedBreakingIds": _keep(state.get("notifiedBreakingIds", {}), cutoff_72h),
        "notifiedBriefingIds": _keep(state.get("notifiedBriefingIds", {}), cutoff_14d),
    }


def select_balanced_candidates(
    candidates: List[Dict[str, Any]],
    max_per_pillar: int,
    max_total: int,
) -> List[Dict[str, Any]]:
    # Deduplicate by urlHash keeping newest
    by_hash: Dict[str, Dict[str, Any]] = {}
    for c in candidates:
        h = c["urlHash"]
        if h not in by_hash or c["publishedTs"] > by_hash[h]["publishedTs"]:
            by_hash[h] = c

    grouped: Dict[str, List[Dict[str, Any]]] = {}
    for c in by_hash.values():
        grouped.setdefault(c["pillar"], []).append(c)

    selected: List[Dict[str, Any]] = []
    for pillar in DEFAULT_PILLARS:
        items = grouped.get(pillar, [])
        # Prefer items that already have an image, then newest
        items.sort(key=lambda x: (1 if x["imageUrl"] else 0, x["publishedTs"]), reverse=True)
        selected.extend(items[:max_per_pillar])

    selected.sort(key=lambda x: x["publishedTs"], reverse=True)
    return selected[:max_total]


def parse_json_response(raw_text: str) -> Any:
    text = (raw_text or "").strip()
    if text.startswith("```"):
        text = re.sub(r"^```(?:json)?\s*", "", text)
        text = re.sub(r"\s*```$", "", text)
    return json.loads(text)


def call_gemini_json(
    client: genai.Client,
    model: str,
    system_prompt: str,
    user_prompt: str,
    max_tokens: int = 8192,
) -> Any:
    last_err: Optional[Exception] = None
    for attempt in range(1, 5):
        try:
            response = client.models.generate_content(
                model=model,
                contents=user_prompt,
                config=types.GenerateContentConfig(
                    system_instruction=system_prompt,
                    temperature=0.25,
                    max_output_tokens=max_tokens,
                    response_mime_type="application/json",
                ),
            )
            return parse_json_response(response.text or "")
        except Exception as exc:
            last_err = exc
            err_str = str(exc).lower()
            retryable = any(
                k in err_str
                for k in ("503", "429", "500", "unavailable", "resource_exhausted", "overloaded", "timeout")
            )
            if attempt < 4 and retryable:
                wait_s = 6 * attempt
                print(f"[Gemini] Tentative {attempt}/4 échouée ({type(exc).__name__}), retry dans {wait_s}s...")
                time.sleep(wait_s)
                continue
            break
    raise RuntimeError(f"Échec Gemini après tentatives : {last_err}")


def format_candidates_for_prompt(candidates: List[Dict[str, Any]]) -> str:
    lines: List[str] = []
    for idx, c in enumerate(candidates):
        lines.append(
            json.dumps(
                {
                    "idx": idx,
                    "pillar": c["pillar"],
                    "sourceName": c["sourceName"],
                    "author": c["author"],
                    "publishedAt": c["publishedAt"],
                    "title": c["rawTitle"],
                    "snippet": c["rawSummary"][:450],
                },
                ensure_ascii=False,
            )
        )
    return "\n".join(lines)


def build_article_record(
    ai_item: Dict[str, Any],
    candidate: Dict[str, Any],
    pillars_map: Dict[str, str],
) -> Optional[Dict[str, Any]]:
    title = str(ai_item.get("title") or "").strip()
    summary = str(ai_item.get("summary") or "").strip()
    paragraphs = [
        str(p).strip()
        for p in (ai_item.get("paragraphs") or [])
        if str(p).strip()
    ]
    if not title or not summary or len(paragraphs) < 2:
        return None
    if len(title) > 95:
        title = title[:92].rstrip() + "…"

    pillar = str(ai_item.get("pillar") or candidate["pillar"]).strip()
    if pillar not in pillars_map:
        pillar = candidate["pillar"]
    pillar_label = pillars_map.get(pillar, candidate["pillarLabel"])

    try:
        score = round(float(ai_item.get("score", 7.0)), 1)
    except (ValueError, TypeError):
        score = 7.0
    score = max(0.0, min(10.0, score))

    author = str(ai_item.get("author") or "").strip()
    if not author or author.lower() in {"unknown", "n/a", "none"}:
        author = candidate["author"] or f"Rédaction {candidate['sourceName']}"

    is_breaking = bool(ai_item.get("isBreaking", False))

    return {
        "id": make_article_id(candidate["url"], title),
        "title": title,
        "summary": summary,
        "paragraphs": paragraphs[:4],
        "author": author,
        "sourceName": candidate["sourceName"],
        "sourceShort": candidate["sourceShort"],
        "sourceColor": candidate["sourceColor"],
        "pillar": pillar,
        "pillarLabel": pillar_label,
        "score": score,
        "isBreaking": is_breaking,
        "publishedAt": candidate["publishedAt"],
        "url": candidate["url"],
        "imageUrl": candidate.get("imageUrl", ""),
    }


def merge_and_prune_articles(
    existing: List[Dict[str, Any]],
    new_items: List[Dict[str, Any]],
    now_utc: datetime,
    min_score: float = 6.5,
    max_items: int = 60,
) -> List[Dict[str, Any]]:
    cutoff = now_utc - timedelta(hours=48)
    by_id: Dict[str, Dict[str, Any]] = {}

    for item in existing + new_items:
        art_id = item.get("id")
        if not art_id:
            continue
        try:
            score = float(item.get("score", 0))
        except (ValueError, TypeError):
            score = 0.0
        if score < min_score:
            continue
        try:
            pub_dt = datetime.fromisoformat(str(item.get("publishedAt", "")).replace("Z", "+00:00"))
        except Exception:
            pub_dt = now_utc
        if pub_dt < cutoff:
            continue
        # Newer version overwrites older if same id (preserves newly fetched imageUrl if any)
        prev = by_id.get(art_id)
        if prev and not item.get("imageUrl") and prev.get("imageUrl"):
            item["imageUrl"] = prev["imageUrl"]
        by_id[art_id] = item

    def sort_key(a: Dict[str, Any]) -> Tuple[int, float]:
        try:
            pub_ts = datetime.fromisoformat(str(a["publishedAt"]).replace("Z", "+00:00")).timestamp()
        except Exception:
            pub_ts = 0.0
        sc = float(a.get("score", 7.0))
        # Freshness + importance: +1 score point = +45 min boost; breaking gets +2h boost
        boost = sc * 2700.0 + (7200.0 if a.get("isBreaking") else 0.0)
        return (1 if a.get("isBreaking") and (now_utc.timestamp() - pub_ts) < 21600 else 0, pub_ts + boost)

    merged = sorted(by_id.values(), key=sort_key, reverse=True)
    return merged[:max_items]


def send_push_notification(payload: Dict[str, Any]) -> bool:
    push_url = os.getenv("NEWS_APP_PUSH_URL", "").strip()
    if not push_url:
        return False
    secret = os.getenv("NEWS_PUSH_SECRET", "").strip()
    headers = {"Content-Type": "application/json"}
    if secret:
        headers["Authorization"] = f"Bearer {secret}"
    try:
        with httpx.Client(timeout=6.0) as client:
            resp = client.post(push_url, json=payload, headers=headers)
            if 200 <= resp.status_code < 300:
                print(f"[Push] Envoyé ({payload.get('kind')}): {payload.get('title', '')[:60]}")
                return True
            print(f"[Push] Échec HTTP {resp.status_code}: {resp.text[:160]}")
            return False
    except Exception as exc:
        print(f"[Push] Erreur réseau ({type(exc).__name__}): {exc}")
        return False


async def run_breaking(
    sources_cfg: Dict[str, Any],
    gemini_client: genai.Client,
    model: str,
    hours: int,
) -> None:
    now_utc = datetime.now(timezone.utc)
    cutoff_utc = now_utc - timedelta(hours=hours)
    pillars_map = sources_cfg.get("pillars", DEFAULT_PILLARS)
    sources = sources_cfg.get("sources", [])

    state = prune_state(load_json_file(STATE_PATH, {}), now_utc)
    seen_urls: Dict[str, str] = state["seenUrls"]

    headers = {"User-Agent": USER_AGENT}
    async with httpx.AsyncClient(follow_redirects=True, headers=headers) as http_client:
        results = await asyncio.gather(
            *[fetch_single_feed(http_client, src, cutoff_utc) for src in sources]
        )

    raw_items: List[Dict[str, Any]] = []
    for batch in results:
        for item in batch:
            if item["urlHash"] not in seen_urls:
                raw_items.append(item)

    candidates = select_balanced_candidates(raw_items, max_per_pillar=8, max_total=35)
    print(f"[Breaking] {len(raw_items)} actus inédites (<{hours}h), {len(candidates)} soumises à Gemini.")

    existing_doc = load_json_file(OUTPUT_PATH, {"articles": [], "briefings": []})
    new_articles: List[Dict[str, Any]] = []

    if candidates:
        system_prompt = (
            "Tu es rédacteur en chef d'un média d'actualité personnelle français haut de gamme.\n"
            "Tu reçois une liste d'articles bruts (en français ou anglais) issus de flux RSS fiables.\n"
            "Tâche :\n"
            "1. Filtre impitoyablement le bruit, le clickbait, le sport mineur, les faits divers anodins et les doublons d'un même sujet.\n"
            "2. Sélectionne uniquement les actualités vraiment importantes (jusqu'à 12 max, score >= 6.5/10).\n"
            "3. Pour chaque actualité retenue, rédige un article complet en français fluide et journalistique "
            "(pour lecture directe dans l'application sans avoir besoin d'ouvrir le lien source).\n"
            "4. Ne mets `isBreaking: true` QUE pour un événement majeur, soudain et immédiat (crise géopolitique, décision politique/économique majeure, annonce IA de premier plan, cyberattaque critique).\n"
            "Réponds UNIQUEMENT en JSON valide respectant ce schéma :\n"
            '{"articles": [{"idx": 0, "title": "Titre FR <= 90 car.", "summary": "Accroche 1-2 phrases.", '
            '"paragraphs": ["Paragraphe 1 (faits clés)", "Paragraphe 2 (contexte)", "Paragraphe 3 (enjeux concrets)"], '
            '"author": "Nom ou Rédaction Source", "pillar": "ia-tech|economie|geopolitique|france|sciences-cyber", '
            '"pillarLabel": "Label FR", "score": 7.8, "isBreaking": false}]}'
        )
        user_prompt = (
            f"Date/heure UTC actuelle : {now_utc.strftime('%Y-%m-%d %H:%M UTC')}.\n"
            f"Candidats :\n{format_candidates_for_prompt(candidates)}"
        )
        data = call_gemini_json(gemini_client, model, system_prompt, user_prompt, max_tokens=8192)
        ai_articles = data.get("articles", []) if isinstance(data, dict) else []

        for ai_item in ai_articles:
            idx = ai_item.get("idx")
            if not isinstance(idx, int) or idx < 0 or idx >= len(candidates):
                continue
            rec = build_article_record(ai_item, candidates[idx], pillars_map)
            if rec:
                new_articles.append(rec)

        await enrich_missing_images(new_articles)

        # Mark all scanned candidates as seen (48h dedup)
        now_iso = now_utc.strftime("%Y-%m-%dT%H:%M:%SZ")
        for c in candidates:
            seen_urls[c["urlHash"]] = now_iso

    merged_articles = merge_and_prune_articles(
        existing_doc.get("articles", []),
        new_articles,
        now_utc,
        min_score=6.5,
        max_items=60,
    )

    # Push breaking notifications (max 2 per run)
    notified_breaking: Dict[str, str] = state["notifiedBreakingIds"]
    push_sent = 0
    for art in new_articles:
        if push_sent >= 2:
            break
        if art["score"] >= 8.5 and art["isBreaking"] and art["id"] not in notified_breaking:
            ok = send_push_notification(
                {
                    "title": art["title"],
                    "body": art["summary"],
                    "url": art["url"],
                    "articleId": art["id"],
                    "tag": f"breaking-{art['id']}",
                    "kind": "breaking",
                    "pillar": art["pillar"],
                }
            )
            if ok:
                notified_breaking[art["id"]] = now_utc.strftime("%Y-%m-%dT%H:%M:%SZ")
                push_sent += 1

    paris_now = now_utc.astimezone(PARIS_TZ)
    output_doc = {
        "generatedAt": now_utc.strftime("%Y-%m-%dT%H:%M:%SZ"),
        "updatedAtParis": paris_now.strftime("%d/%m/%Y %H:%M"),
        "pillars": pillars_map,
        "articles": merged_articles,
        "briefings": existing_doc.get("briefings", [])[:21],
    }

    save_json_file(OUTPUT_PATH, output_doc)
    save_json_file(STATE_PATH, state)
    with_img = sum(1 for a in merged_articles if a.get("imageUrl"))
    print(
        f"[Breaking] Sauvegardé {len(merged_articles)} articles "
        f"({with_img}/{len(merged_articles)} avec image) dans {OUTPUT_PATH}."
    )


async def run_briefing(
    sources_cfg: Dict[str, Any],
    gemini_client: genai.Client,
    model: str,
    slot: str,
    hours: int,
) -> None:
    now_utc = datetime.now(timezone.utc)
    paris_now = now_utc.astimezone(PARIS_TZ)
    cutoff_utc = now_utc - timedelta(hours=hours)
    pillars_map = sources_cfg.get("pillars", DEFAULT_PILLARS)
    sources = sources_cfg.get("sources", [])
    slot_label = SLOT_LABELS[slot]

    state = prune_state(load_json_file(STATE_PATH, {}), now_utc)

    headers = {"User-Agent": USER_AGENT}
    async with httpx.AsyncClient(follow_redirects=True, headers=headers) as http_client:
        results = await asyncio.gather(
            *[fetch_single_feed(http_client, src, cutoff_utc) for src in sources]
        )

    raw_items: List[Dict[str, Any]] = [item for batch in results for item in batch]
    candidates = select_balanced_candidates(raw_items, max_per_pillar=9, max_total=45)
    print(f"[Briefing:{slot}] {len(raw_items)} actus (<{hours}h), {len(candidates)} soumises à Gemini.")

    if not candidates:
        raise RuntimeError("Aucun article RSS récupéré pour le briefing.")

    system_prompt = (
        f"Tu es rédacteur en chef d'un média d'actualité personnelle français haut de gamme.\n"
        f"Tu prépares l'édition « {slot_label} ».\n"
        "Tâche :\n"
        "1. Écarte le bruit, le clickbait, le sport mineur, les faits divers et les doublons.\n"
        "2. Sélectionne entre 8 et 12 articles majeurs couvrant impérativement les 5 piliers "
        "(`ia-tech`, `economie`, `geopolitique`, `france`, `sciences-cyber`) — au moins 1 à 2 articles par pilier.\n"
        "3. Pour chaque article, rédige :\n"
        "   - `title` : titre journalistique percutant et factuel en français (max 90 caractères)\n"
        "   - `summary` : accroche courte de 1 à 2 phrases en français\n"
        "   - `paragraphs` : tableau de 3 à 4 paragraphes complets, fluides et informatifs en français "
        "(faits précis, contexte, enjeux concrets) permettant de lire toute l'actualité dans l'app.\n"
        "   - `author` : nom du journaliste si présent dans le candidat, sinon `Rédaction <sourceName>`\n"
        "   - `pillar` et `pillarLabel`, `score` (float sur 10), `isBreaking` (true uniquement pour un événement majeur immédiat).\n"
        "4. Rédige aussi un `headline` éditorial pour l'édition (max 95 car.) et `highlights` (exactement 3 puces synthétiques).\n"
        "Réponds UNIQUEMENT en JSON valide selon ce schéma :\n"
        '{"headline": "...", "highlights": ["...", "...", "..."], "articles": ['
        '{"idx": 0, "title": "...", "summary": "...", "paragraphs": ["...", "...", "..."], '
        '"author": "...", "pillar": "ia-tech", "pillarLabel": "IA & Tech", "score": 8.1, "isBreaking": false}]}'
    )
    user_prompt = (
        f"Édition : {slot_label} — {paris_now.strftime('%d/%m/%Y %H:%M')} (Paris).\n"
        f"Candidats :\n{format_candidates_for_prompt(candidates)}"
    )

    data = call_gemini_json(gemini_client, model, system_prompt, user_prompt, max_tokens=12288)
    headline = str(data.get("headline") or f"{slot_label} — L'essentiel de l'actualité").strip()
    highlights = [str(h).strip() for h in (data.get("highlights") or []) if str(h).strip()][:3]

    briefing_articles: List[Dict[str, Any]] = []
    seen_idx = set()
    for ai_item in data.get("articles") or []:
        idx = ai_item.get("idx")
        if not isinstance(idx, int) or idx < 0 or idx >= len(candidates) or idx in seen_idx:
            continue
        seen_idx.add(idx)
        rec = build_article_record(ai_item, candidates[idx], pillars_map)
        if rec:
            briefing_articles.append(rec)

    if not briefing_articles:
        raise RuntimeError("Gemini n'a retourné aucun article valide pour le briefing.")

    await enrich_missing_images(briefing_articles)

    date_paris = paris_now.strftime("%Y-%m-%d")
    briefing_id = f"{date_paris}-{slot}"
    briefing_entry = {
        "id": briefing_id,
        "date": date_paris,
        "slot": slot,
        "slotLabel": slot_label,
        "generatedAt": now_utc.strftime("%Y-%m-%dT%H:%M:%SZ"),
        "generatedAtParis": paris_now.strftime("%d/%m/%Y %H:%M"),
        "headline": headline,
        "highlights": highlights,
        "articles": briefing_articles,
    }

    existing_doc = load_json_file(OUTPUT_PATH, {"articles": [], "briefings": []})
    existing_briefings = [
        b for b in existing_doc.get("briefings", []) if b.get("id") != briefing_id
    ]
    briefings = [briefing_entry] + existing_briefings
    briefings = briefings[:21]

    merged_articles = merge_and_prune_articles(
        existing_doc.get("articles", []),
        briefing_articles,
        now_utc,
        min_score=6.5,
        max_items=60,
    )

    # Mark briefing articles as seen so breaking runs won't duplicate them
    now_iso = now_utc.strftime("%Y-%m-%dT%H:%M:%SZ")
    for art in briefing_articles:
        state["seenUrls"][url_hash(art["url"])] = now_iso

    # Send 1 recap push notification if configured & not already sent
    if briefing_id not in state["notifiedBriefingIds"]:
        ok = send_push_notification(
            {
                "title": f"{slot_label} — {headline}",
                "body": " · ".join(highlights[:2]) if highlights else briefing_articles[0]["title"],
                "url": "",
                "articleId": briefing_id,
                "tag": f"briefing-{briefing_id}",
                "kind": "briefing",
                "pillar": "all",
            }
        )
        if ok:
            state["notifiedBriefingIds"][briefing_id] = now_iso

    output_doc = {
        "generatedAt": now_utc.strftime("%Y-%m-%dT%H:%M:%SZ"),
        "updatedAtParis": paris_now.strftime("%d/%m/%Y %H:%M"),
        "pillars": pillars_map,
        "articles": merged_articles,
        "briefings": briefings,
    }

    save_json_file(OUTPUT_PATH, output_doc)
    save_json_file(STATE_PATH, state)

    with_img = sum(1 for a in briefing_articles if a.get("imageUrl"))
    pillars_covered = sorted({a["pillar"] for a in briefing_articles})
    print(
        f"[Briefing:{slot}] Édition '{briefing_id}' générée : {len(briefing_articles)} articles "
        f"({with_img}/{len(briefing_articles)} avec image), piliers={pillars_covered}."
    )


def main() -> None:
    parser = argparse.ArgumentParser(description="Moteur d'actualité personnelle Horizon Radar")
    parser.add_argument(
        "--mode",
        choices=["breaking", "briefing"],
        required=True,
        help="Mode d'exécution : breaking (30m) ou briefing (matin/midi/soir)",
    )
    parser.add_argument(
        "--slot",
        choices=["morning", "midday", "evening"],
        default="midday",
        help="Créneau du briefing (requis en mode briefing)",
    )
    parser.add_argument(
        "--hours",
        type=int,
        default=0,
        help="Fenêtre temporelle en heures (défaut : 6h en breaking, 24h en briefing)",
    )
    args = parser.parse_args()

    api_key, model = load_env_and_model()
    if not SOURCES_PATH.exists():
        raise FileNotFoundError(f"Fichier introuvable : {SOURCES_PATH}")

    sources_cfg = json.loads(SOURCES_PATH.read_text(encoding="utf-8"))
    gemini_client = genai.Client(api_key=api_key)

    if args.mode == "breaking":
        hours = args.hours if args.hours > 0 else 6
        asyncio.run(run_breaking(sources_cfg, gemini_client, model, hours))
    else:
        hours = args.hours if args.hours > 0 else 24
        asyncio.run(run_briefing(sources_cfg, gemini_client, model, args.slot, hours))


if __name__ == "__main__":
    main()
