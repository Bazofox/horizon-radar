#!/usr/bin/env python3
"""Générateur statique 100 % français (sans Jekyll) pour Horizon Radar.

Lit les briefings Markdown depuis :
1. Les archives existantes de la branche `origin/gh-pages` (briefings/*.md ou _posts/*-summary-fr.md)
2. Les briefings locaux dans `data/summaries/*.md` (prioritaires pour une même date)

Produit un dossier `site/` prêt pour GitHub Pages :
- `site/.nojekyll`
- `site/index.html`
- `site/briefings/YYYY-MM-DD.md` (archives Markdown conservées entre deux runs CI)
"""

from __future__ import annotations

import hashlib
import html
import json
import re
import subprocess
import unicodedata
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Tuple

import markdown

ROOT_DIR = Path(__file__).resolve().parent.parent
SUMMARIES_DIR = ROOT_DIR / "data" / "summaries"
SITE_DIR = ROOT_DIR / "site"
BRIEFINGS_OUT_DIR = SITE_DIR / "briefings"

DATE_RE = re.compile(r"(\d{4}-\d{2}-\d{2})")

MOIS_FR = [
    "",
    "janvier",
    "février",
    "mars",
    "avril",
    "mai",
    "juin",
    "juillet",
    "août",
    "septembre",
    "octobre",
    "novembre",
    "décembre",
]

JOURS_FR = [
    "Lundi",
    "Mardi",
    "Mercredi",
    "Jeudi",
    "Vendredi",
    "Samedi",
    "Dimanche",
]


def format_date_fr(date_str: str) -> str:
    try:
        dt = datetime.strptime(date_str, "%Y-%m-%d")
        return f"{JOURS_FR[dt.weekday()]} {dt.day} {MOIS_FR[dt.month]} {dt.year}"
    except ValueError:
        return date_str


def format_date_short_fr(date_str: str) -> str:
    try:
        dt = datetime.strptime(date_str, "%Y-%m-%d")
        return f"{dt.day:02d} {MOIS_FR[dt.month][:4].rstrip('.')} {dt.year}"
    except ValueError:
        return date_str


def clean_markdown(raw: str) -> str:
    text = raw.replace("\r\n", "\n").strip()

    # Supprimer le front-matter YAML Jekyll s'il est présent
    if text.startswith("---\n"):
        end_idx = text.find("\n---\n", 4)
        if end_idx != -1:
            text = text[end_idx + 5 :].lstrip()

    # Supprimer les balises Liquid {% raw %} / {% endraw %}
    text = re.sub(r"\{%\s*(?:end)?raw\s*%\}", "", text)

    # Supprimer le titre H1 redondant "# Horizon Daily - YYYY-MM-DD"
    text = re.sub(r"^#\s+Horizon Daily\s*-\s*\d{4}-\d{2}-\d{2}\s*\n+", "", text)

    # Traduire la ligne de compteur générée en anglais par Horizon
    text = re.sub(
        r"^>\s*From\s+(\d+)\s+items,\s+(\d+)\s+important content pieces were selected\s*$",
        r"> \2 articles retenus sur \1 analysés",
        text,
        flags=re.MULTILINE,
    )

    # Nettoyer les parenthèses échappées \( \) et &amp; dans les titres Markdown
    text = text.replace(r"\(", "(").replace(r"\)", ")")
    text = text.replace("&amp;", "&")

    return text.strip()


def load_from_git_gh_pages() -> Dict[str, str]:
    """Récupère les anciens briefings français depuis origin/gh-pages si disponible."""
    briefings: Dict[str, str] = {}
    try:
        res = subprocess.run(
            ["git", "ls-tree", "-r", "--name-only", "origin/gh-pages"],
            cwd=ROOT_DIR,
            capture_output=True,
            text=True,
            check=False,
        )
        if res.returncode != 0:
            return briefings
        files = [line.strip() for line in res.stdout.splitlines() if line.strip()]
    except OSError:
        return briefings

    # 1. Anciens posts Jekyll (_posts/*-summary-fr.md)
    # 2. Archives propres (briefings/YYYY-MM-DD.md) — prioritaires sur _posts
    candidates: List[str] = [
        f for f in files if f.startswith("_posts/") and f.endswith("-summary-fr.md")
    ] + [
        f for f in files if f.startswith("briefings/") and f.endswith(".md")
    ]

    for rel_path in candidates:
        m = DATE_RE.search(rel_path)
        if not m:
            continue
        date_str = m.group(1)
        show = subprocess.run(
            ["git", "show", f"origin/gh-pages:{rel_path}"],
            cwd=ROOT_DIR,
            capture_output=True,
            text=True,
            check=False,
        )
        if show.returncode == 0 and show.stdout.strip():
            cleaned = clean_markdown(show.stdout)
            if cleaned:
                briefings[date_str] = cleaned
    return briefings


def load_local_summaries() -> Dict[str, str]:
    """Lit les briefings locaux générés dans data/summaries/."""
    briefings: Dict[str, str] = {}
    if not SUMMARIES_DIR.exists():
        return briefings
    for path in sorted(SUMMARIES_DIR.glob("*.md")):
        m = DATE_RE.search(path.name)
        if not m:
            continue
        date_str = m.group(1)
        content = clean_markdown(path.read_text(encoding="utf-8"))
        if content:
            briefings[date_str] = content
    return briefings


def render_markdown_to_html(md_text: str) -> str:
    rendered = markdown.markdown(
        md_text,
        extensions=["extra", "sane_lists", "nl2br"],
        output_format="html5",
    )
    # Ouvrir tous les liens externes dans un nouvel onglet
    rendered = re.sub(
        r'<a\s+href="(https?://[^"]+)"',
        r'<a href="\1" target="_blank" rel="noopener noreferrer"',
        rendered,
    )
    return rendered


def extract_stats(md_text: str) -> Tuple[int, int]:
    """Retourne (nb_articles_h3, nb_profils_h2)."""
    articles = len(re.findall(r"^###\s+", md_text, flags=re.MULTILINE))
    profiles = len(re.findall(r"^##\s+", md_text, flags=re.MULTILINE))
    return articles, profiles


def build_html(entries: List[dict], generated_at: str) -> str:
    payload_json = json.dumps(entries, ensure_ascii=False).replace("</", "<\\/")
    latest_date_fr = entries[0]["date_fr"] if entries else "Aucun briefing disponible"
    total_count = len(entries)

    return f"""<!DOCTYPE html>
<html lang="fr">
<head>
  <meta charset="UTF-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1.0" />
  <title>Horizon Radar — Veille Quotidienne</title>
  <meta name="description" content="Veille quotidienne automatisée en français : Résilience & Crises France (L'Opération 72h) et Tech, IA & Business Indie." />
  <style>
    :root {{
      --bg: #0B0C10;
      --surface: #13151B;
      --surface-hover: #1A1D26;
      --text: #F4F0EA;
      --muted: #9E9A93;
      --accent: #D99B52;
      --accent-hover: #F0C27B;
      --accent-soft: rgba(217, 155, 82, 0.14);
      --border: rgba(255, 255, 255, 0.08);
      --border-accent: rgba(217, 155, 82, 0.35);
    }}

    * {{
      box-sizing: border-box;
    }}

    html {{
      scroll-behavior: smooth;
    }}

    body {{
      margin: 0;
      background-color: var(--bg);
      color: var(--text);
      font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", "Inter", Roboto, Helvetica, Arial, sans-serif;
      line-height: 1.65;
      -webkit-font-smoothing: antialiased;
    }}

    .wrapper {{
      max-width: 1120px;
      margin: 0 auto;
      padding: 28px 20px 64px;
    }}

    header {{
      display: flex;
      flex-wrap: wrap;
      align-items: flex-end;
      justify-content: space-between;
      gap: 16px;
      padding-bottom: 22px;
      border-bottom: 1px solid var(--border);
      margin-bottom: 28px;
    }}

    .brand h1 {{
      margin: 0;
      font-size: clamp(1.6rem, 3vw, 2.15rem);
      font-weight: 700;
      letter-spacing: -0.02em;
      color: var(--text);
    }}

    .brand h1 span {{
      color: var(--accent);
    }}

    .brand p {{
      margin: 6px 0 0;
      color: var(--muted);
      font-size: 0.95rem;
    }}

    .status-pill {{
      display: inline-flex;
      align-items: center;
      gap: 8px;
      padding: 8px 14px;
      border-radius: 999px;
      background: var(--surface);
      border: 1px solid var(--border-accent);
      color: var(--accent-hover);
      font-size: 0.85rem;
      font-weight: 600;
    }}

    .status-dot {{
      width: 8px;
      height: 8px;
      border-radius: 50%;
      background: var(--accent);
      box-shadow: 0 0 10px var(--accent);
    }}

    .layout {{
      display: grid;
      grid-template-columns: 240px minmax(0, 1fr);
      gap: 28px;
      align-items: start;
    }}

    aside {{
      position: sticky;
      top: 20px;
      background: var(--surface);
      border: 1px solid var(--border);
      border-radius: 16px;
      padding: 16px;
    }}

    .aside-title {{
      margin: 0 0 12px;
      font-size: 0.78rem;
      font-weight: 700;
      text-transform: uppercase;
      letter-spacing: 0.08em;
      color: var(--muted);
    }}

    .date-list {{
      display: flex;
      flex-direction: column;
      gap: 8px;
    }}

    .date-btn {{
      appearance: none;
      width: 100%;
      text-align: left;
      background: transparent;
      border: 1px solid var(--border);
      border-radius: 12px;
      padding: 10px 12px;
      color: var(--text);
      cursor: pointer;
      transition: all 0.18s ease;
      display: flex;
      flex-direction: column;
      gap: 2px;
    }}

    .date-btn:hover {{
      background: var(--surface-hover);
      border-color: var(--border-accent);
    }}

    .date-btn.active {{
      background: var(--accent-soft);
      border-color: var(--accent);
      color: var(--text);
    }}

    .date-btn .d-main {{
      font-size: 0.92rem;
      font-weight: 600;
    }}

    .date-btn .d-meta {{
      font-size: 0.78rem;
      color: var(--muted);
    }}

    .date-btn.active .d-meta {{
      color: var(--accent-hover);
    }}

    main {{
      min-width: 0;
    }}

    .briefing-card {{
      background: var(--surface);
      border: 1px solid var(--border);
      border-radius: 18px;
      padding: 28px 30px;
      box-shadow: 0 16px 40px rgba(0, 0, 0, 0.35);
    }}

    .briefing-header {{
      display: flex;
      flex-wrap: wrap;
      align-items: center;
      justify-content: space-between;
      gap: 12px;
      padding-bottom: 18px;
      margin-bottom: 22px;
      border-bottom: 1px solid var(--border);
    }}

    .briefing-header h2 {{
      margin: 0;
      font-size: clamp(1.25rem, 2.4vw, 1.6rem);
      color: var(--text);
    }}

    .briefing-meta {{
      font-size: 0.85rem;
      color: var(--accent-hover);
      background: var(--accent-soft);
      border: 1px solid var(--border-accent);
      padding: 4px 12px;
      border-radius: 999px;
      font-weight: 600;
    }}

    .briefing-body blockquote {{
      margin: 0 0 20px;
      padding: 12px 16px;
      border-left: 3px solid var(--accent);
      background: rgba(217, 155, 82, 0.08);
      border-radius: 0 10px 10px 0;
      color: var(--accent-hover);
      font-weight: 500;
    }}

    .briefing-body h2 {{
      margin: 32px 0 16px;
      padding: 10px 14px;
      background: rgba(255, 255, 255, 0.03);
      border-left: 4px solid var(--accent);
      border-radius: 0 10px 10px 0;
      font-size: 1.2rem;
      color: var(--accent-hover);
    }}

    .briefing-body h3 {{
      margin: 26px 0 10px;
      font-size: 1.08rem;
      line-height: 1.45;
      color: var(--text);
    }}

    .briefing-body a {{
      color: var(--accent-hover);
      text-decoration: none;
      border-bottom: 1px solid rgba(240, 194, 123, 0.35);
      transition: color 0.15s ease, border-color 0.15s ease;
    }}

    .briefing-body a:hover {{
      color: #FFFFFF;
      border-bottom-color: var(--accent);
    }}

    .briefing-body p {{
      margin: 10px 0;
      color: #E7E3DC;
    }}

    .briefing-body ol, .briefing-body ul {{
      padding-left: 20px;
      margin: 10px 0 18px;
    }}

    .briefing-body li {{
      margin: 6px 0;
    }}

    .briefing-body hr {{
      border: 0;
      border-top: 1px solid var(--border);
      margin: 24px 0;
    }}

    .briefing-body code {{
      background: rgba(217, 155, 82, 0.12);
      color: var(--accent-hover);
      padding: 2px 7px;
      border-radius: 6px;
      font-size: 0.85em;
      font-family: inherit;
    }}

    .briefing-body strong {{
      color: var(--text);
    }}

    .empty-state {{
      text-align: center;
      padding: 48px 20px;
      color: var(--muted);
    }}

    footer {{
      margin-top: 40px;
      padding-top: 18px;
      border-top: 1px solid var(--border);
      display: flex;
      flex-wrap: wrap;
      justify-content: space-between;
      gap: 12px;
      color: var(--muted);
      font-size: 0.82rem;
    }}

    @media (max-width: 820px) {{
      .layout {{
        grid-template-columns: 1fr;
        gap: 18px;
      }}

      aside {{
        position: static;
        padding: 14px;
      }}

      .date-list {{
        flex-direction: row;
        overflow-x: auto;
        padding-bottom: 4px;
      }}

      .date-btn {{
        width: auto;
        min-width: 155px;
        flex-shrink: 0;
      }}

      .briefing-card {{
        padding: 20px 18px;
      }}
    }}
  </style>
</head>
<body>
  <div class="wrapper">
    <header>
      <div class="brand">
        <h1>Horizon <span>Radar</span></h1>
        <p>Veille quotidienne automatisée · Résilience France (L'Opération 72h) &amp; Tech / IA</p>
      </div>
      <div class="status-pill">
        <span class="status-dot" aria-hidden="true"></span>
        <span>Dernier briefing : {html.escape(latest_date_fr)}</span>
      </div>
    </header>

    <div class="layout">
      <aside aria-label="Archives par date">
        <p class="aside-title">Briefings ({total_count})</p>
        <div id="date-list" class="date-list"></div>
      </aside>

      <main>
        <article id="briefing-view" class="briefing-card">
          <div class="empty-state">Chargement du dernier briefing…</div>
        </article>
      </main>
    </div>

    <footer>
      <span>Horizon Radar · Généré automatiquement sans Jekyll</span>
      <span>Dernière mise à jour : {html.escape(generated_at)} UTC</span>
    </footer>
  </div>

  <script>
    const BRIEFINGS = {payload_json};
    const dateListEl = document.getElementById("date-list");
    const viewEl = document.getElementById("briefing-view");

    function renderBriefing(index) {{
      const item = BRIEFINGS[index];
      if (!item) {{
        viewEl.innerHTML = '<div class="empty-state">Aucun briefing disponible pour le moment.</div>';
        return;
      }}
      document.querySelectorAll(".date-btn").forEach((btn, idx) => {{
        btn.classList.toggle("active", idx === index);
      }});
      viewEl.innerHTML = `
        <div class="briefing-header">
          <h2>${{item.date_fr}}</h2>
          <span class="briefing-meta">${{item.article_count}} article${{item.article_count > 1 ? "s" : ""}} retenu${{item.article_count > 1 ? "s" : ""}}</span>
        </div>
        <div class="briefing-body">${{item.html}}</div>
      `;
    }}

    if (!BRIEFINGS.length) {{
      dateListEl.innerHTML = '<span style="color:#9E9A93;font-size:0.85rem;">Aucune archive</span>';
      renderBriefing(-1);
    }} else {{
      BRIEFINGS.forEach((item, idx) => {{
        const btn = document.createElement("button");
        btn.type = "button";
        btn.className = "date-btn" + (idx === 0 ? " active" : "");
        btn.innerHTML = `<span class="d-main">${{item.date_short}}</span><span class="d-meta">${{item.article_count}} article${{item.article_count > 1 ? "s" : ""}}</span>`;
        btn.addEventListener("click", () => renderBriefing(idx));
        dateListEl.appendChild(btn);
      }});
      renderBriefing(0);
    }}
  </script>
</body>
</html>
"""


PROFILE_LABELS: Dict[str, str] = {
    "resilience-fr": "Résilience & Crises France",
    "tech-ia-business": "Tech, IA & Business Indie",
}


def normalize_profile(anchor_id: str, heading: str) -> str:
    combined = f"{anchor_id} {heading}".lower()
    if "resilience-fr" in combined or "résilience" in combined or "resilience" in combined or "72h" in combined:
        return "resilience-fr"
    return "tech-ia-business"


def slugify_id(date_str: str, title: str, url: str) -> str:
    normalized = unicodedata.normalize("NFKD", title).encode("ascii", "ignore").decode("ascii").lower()
    slug = re.sub(r"[^a-z0-9]+", "-", normalized).strip("-")[:42].rstrip("-")
    short_hash = hashlib.sha1(f"{date_str}|{url or title}".encode("utf-8")).hexdigest()[:8]
    return f"{date_str}-{slug}-{short_hash}" if slug else f"{date_str}-{short_hash}"


def parse_briefing_items(date_str: str, md_text: str) -> List[Dict[str, Any]]:
    """Extrait les articles structurés d'un briefing Markdown Horizon."""
    items: List[Dict[str, Any]] = []
    lines = md_text.splitlines()
    current_profile_heading = ""
    current_anchor_id = ""

    i = 0
    n = len(lines)
    while i < n:
        line = lines[i].strip()

        if line.startswith("## "):
            current_profile_heading = line[3:].strip()
            i += 1
            continue

        anchor_match = re.match(r'^<a\s+id="([^"]+)"></a>$', line)
        if anchor_match:
            current_anchor_id = anchor_match.group(1)
            i += 1
            continue

        if line.startswith("### "):
            header = line[4:].strip()
            link_match = re.match(r'^\[(.+?)\]\((https?://[^)]+)\)(.*)$', header)
            if link_match:
                title = link_match.group(1).strip()
                url = link_match.group(2).strip()
                trailing = link_match.group(3)
            else:
                title = re.sub(r"\s*⭐️?\s*\d+(?:\.\d+)?/10\s*$", "", header).strip()
                url = ""
                trailing = header

            score_match = re.search(r"(\d+(?:\.\d+)?)\s*/\s*10", trailing)
            score = float(score_match.group(1)) if score_match else 7.0

            profile = normalize_profile(current_anchor_id, current_profile_heading)
            profile_label = PROFILE_LABELS[profile]

            # Collecter le bloc d'article jusqu'au prochain --- ou titre ## / ### / <a id=
            block_lines: List[str] = []
            j = i + 1
            while j < n:
                nxt = lines[j].strip()
                if nxt == "---" or nxt.startswith("## ") or nxt.startswith("### ") or nxt.startswith('<a id="'):
                    break
                block_lines.append(nxt)
                j += 1

            summary_parts: List[str] = []
            hook_idea = ""
            seo_angle = ""
            tags: List[str] = []

            for b_line in block_lines:
                if not b_line:
                    continue

                if b_line.startswith("**Tags**"):
                    raw_tags = re.findall(r"`?#([^`,\s]+)`?", b_line)
                    tags = [t.strip().lower() for t in raw_tags if t.strip()]
                    continue

                block_match = re.match(r"^\*\*「([^」]+)」\*\*\s*(.+)$", b_line)
                if block_match:
                    label = block_match.group(1).lower()
                    value = block_match.group(2).strip()
                    if any(k in label for k in ("format court", "hook", "tiktok", "short", "accroche")):
                        hook_idea = value
                    elif "seo" in label:
                        seo_angle = value
                    continue

                # Ignorer la ligne de métadonnées source (ex: "rss · Next.ink · Dec 24, 15:06")
                if re.match(r"^(rss|hackernews|reddit|github|telegram|twitter|google_news|gdelt)\s*·", b_line, re.IGNORECASE):
                    continue

                if not summary_parts:
                    summary_parts.append(b_line)

            items.append(
                {
                    "id": slugify_id(date_str, title, url),
                    "date": date_str,
                    "profile": profile,
                    "profileLabel": profile_label,
                    "title": title,
                    "score": score,
                    "summary": " ".join(summary_parts).strip(),
                    "url": url,
                    "hookIdea": hook_idea,
                    "seoAngle": seo_angle,
                    "tags": tags,
                }
            )
            current_anchor_id = ""
            i = j
            continue

        i += 1

    return items


def main() -> None:
    briefings = load_from_git_gh_pages()
    local_briefings = load_local_summaries()

    # Les briefings locaux de la session courante priment pour une même date
    briefings.update(local_briefings)

    SITE_DIR.mkdir(parents=True, exist_ok=True)
    BRIEFINGS_OUT_DIR.mkdir(parents=True, exist_ok=True)

    # Désactiver Jekyll sur GitHub Pages
    (SITE_DIR / ".nojekyll").write_text("", encoding="utf-8")

    sorted_dates = sorted(briefings.keys(), reverse=True)
    entries: List[dict] = []
    feed_items: List[Dict[str, Any]] = []

    for idx, date_str in enumerate(sorted_dates):
        md_text = briefings[date_str]
        # Sauvegarder la copie Markdown propre dans site/briefings/ pour les futurs runs CI
        (BRIEFINGS_OUT_DIR / f"{date_str}.md").write_text(md_text + "\n", encoding="utf-8")
        article_count, profile_count = extract_stats(md_text)
        entries.append(
            {
                "date": date_str,
                "date_fr": format_date_fr(date_str),
                "date_short": format_date_short_fr(date_str),
                "article_count": article_count,
                "profile_count": profile_count,
                "html": render_markdown_to_html(md_text),
            }
        )
        # Export JSON limité aux 7 derniers briefings (les plus récents en premier)
        if idx < 7:
            feed_items.extend(parse_briefing_items(date_str, md_text))

    now_utc = datetime.now(timezone.utc)
    generated_at_display = now_utc.strftime("%Y-%m-%d %H:%M")
    generated_at_iso = now_utc.strftime("%Y-%m-%dT%H:%M:%SZ")

    html_output = build_html(entries, generated_at_display)
    (SITE_DIR / "index.html").write_text(html_output, encoding="utf-8")

    feed_payload: Dict[str, Any] = {
        "generatedAt": generated_at_iso,
        "latestDate": sorted_dates[0] if sorted_dates else "",
        "totalBriefings": min(len(sorted_dates), 7),
        "items": feed_items,
    }
    (SITE_DIR / "feed.json").write_text(
        json.dumps(feed_payload, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )

    personal_src = ROOT_DIR / "data" / "personal-news.json"
    personal_dst = SITE_DIR / "personal-news.json"
    if personal_src.exists():
        personal_dst.write_text(personal_src.read_text(encoding="utf-8"), encoding="utf-8")
    else:
        show_personal = subprocess.run(
            ["git", "show", "origin/gh-pages:personal-news.json"],
            cwd=ROOT_DIR,
            capture_output=True,
            text=True,
            check=False,
        )
        if show_personal.returncode == 0 and show_personal.stdout.strip():
            personal_dst.write_text(show_personal.stdout, encoding="utf-8")

    print(
        f"Site statique généré dans {SITE_DIR} "
        f"({len(entries)} briefing(s), {len(feed_items)} item(s) dans feed.json)."
    )


if __name__ == "__main__":
    main()
