#!/usr/bin/env python3
"""Build an RSS feed of the papers Journal Club (journalclub.io) picks.

Journal Club has no public feed, but its episode archive page lists every
episode title publicly. This script:

  1. reads https://journalclub.io/episodes
  2. takes each episode's id, title and (for free samples) its page link
  3. dates each episode from its id (a MongoDB ObjectId, whose first
     4 bytes are the time it was created)
  4. looks each title up on Crossref to find the paper's DOI, journal,
     authors and abstract (cached in state.json so each paper is looked
     up once)
  5. writes an RSS 2.0 feed

Standard library only. Usage:

  python3 build_feed.py --out docs/feed.xml --state state.json \
      [--self-url https://example.github.io/journalclub-feed/feed.xml]
"""

from __future__ import annotations

import argparse
import datetime as dt
import difflib
import html
import json
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from email.utils import format_datetime
from pathlib import Path
from xml.sax.saxutils import escape

SITE = "https://journalclub.io"
ARCHIVE_URL = f"{SITE}/episodes"
USER_AGENT = "journalclub-feed/1.0 (personal RSS builder)"
CROSSREF = "https://api.crossref.org/works"
MAX_ITEMS = 200          # newest N episodes kept in the feed
MAX_LOOKUP_TRIES = 3     # give up on a title Crossref can't match after this
MATCH_THRESHOLD = 0.90   # title similarity needed to accept a Crossref hit

CARD_RE = re.compile(
    r'<tr class="episode-card" data-episode-id="([0-9a-f]{24})">(.*?)</tr>',
    re.S,
)
TITLE_RE = re.compile(r"<td[^>]*>(.*?)</td>", re.S)
HREF_RE = re.compile(r'href="(/episodes/[^"]+)"')
TAG_RE = re.compile(r"<[^>]+>")


def fetch(url: str, timeout: int = 30, retries: int = 4) -> bytes:
    """GET a URL, backing off and retrying when rate-limited (HTTP 429/503)."""
    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    for attempt in range(retries + 1):
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                return resp.read()
        except urllib.error.HTTPError as exc:
            if exc.code not in (429, 503) or attempt == retries:
                raise
            wait = exc.headers.get("Retry-After")
            time.sleep(int(wait) if wait and wait.isdigit() else 5 * 2 ** attempt)
    raise RuntimeError("unreachable")


def clean(text: str) -> str:
    return re.sub(r"\s+", " ", html.unescape(TAG_RE.sub(" ", text))).strip()


def parse_archive(page: str) -> list[dict]:
    """Return episodes in page order (newest first), one per id."""
    episodes: dict[str, dict] = {}
    for ep_id, body in CARD_RE.findall(page):
        title_m = TITLE_RE.search(body)
        if not title_m:
            continue
        title = clean(title_m.group(1))
        href = HREF_RE.search(body)
        ep = episodes.get(ep_id)
        if ep is None:
            episodes[ep_id] = ep = {"id": ep_id, "title": title, "page": None}
        if href:
            ep["page"] = SITE + href.group(1)
    return list(episodes.values())


def objectid_time(ep_id: str) -> dt.datetime:
    return dt.datetime.fromtimestamp(int(ep_id[:8], 16), tz=dt.timezone.utc)


def norm(title: str) -> str:
    return re.sub(r"[^a-z0-9]+", " ", title.lower()).strip()


def lookup_paper(title: str) -> dict | None:
    query = urllib.parse.urlencode({
        "query.bibliographic": title,
        "rows": 5,
        "select": "DOI,title,container-title,author,abstract,published,URL,type",
    })
    data = json.loads(fetch(f"{CROSSREF}?{query}"))
    # Rank by title similarity, then prefer the published article over a
    # preprint. Peer-review reports share the paper's title, so skip them.
    type_rank = {"journal-article": 2, "proceedings-article": 2, "posted-content": 1}
    best, best_score, best_key = None, 0.0, (-1.0, -1)
    for item in data.get("message", {}).get("items", []):
        if item.get("type") in ("peer-review", "component", "other"):
            continue
        cand = (item.get("title") or [""])[0]
        score = difflib.SequenceMatcher(None, norm(title), norm(cand)).ratio()
        key = (round(score, 2), type_rank.get(item.get("type"), 0))
        if key > best_key:
            best, best_score, best_key = item, score, key
    if not best or best_score < MATCH_THRESHOLD:
        return None
    authors = [
        " ".join(p for p in (a.get("given"), a.get("family")) if p)
        for a in best.get("author", [])
    ]
    year = None
    parts = (best.get("published") or {}).get("date-parts") or [[None]]
    if parts and parts[0]:
        year = parts[0][0]
    return {
        "doi": best.get("DOI"),
        "journal": (best.get("container-title") or [""])[0],
        "authors": [a for a in authors if a],
        "year": year,
        "abstract": clean(best.get("abstract") or ""),
        "match": round(best_score, 3),
    }


def load_state(path: Path) -> dict:
    if path.exists():
        return json.loads(path.read_text())
    return {"papers": {}}


def describe(ep: dict, paper: dict | None) -> str:
    parts = []
    if paper:
        meta = []
        if paper.get("journal"):
            meta.append(f"<i>{escape(paper['journal'])}</i>")
        if paper.get("year"):
            meta.append(str(paper["year"]))
        authors = paper.get("authors") or []
        if authors:
            names = ", ".join(authors[:3]) + (" et al." if len(authors) > 3 else "")
            meta.append(escape(names))
        if meta:
            parts.append("<p>" + " · ".join(meta) + "</p>")
        if paper.get("abstract"):
            abstract = paper["abstract"]
            if len(abstract) > 1500:
                abstract = abstract[:1500].rsplit(" ", 1)[0] + "…"
            parts.append(f"<p>{escape(abstract)}</p>")
    links = []
    if paper and paper.get("doi"):
        links.append(f'<a href="https://doi.org/{escape(paper["doi"])}">Read the paper</a>')
    else:
        scholar = "https://scholar.google.com/scholar?" + urllib.parse.urlencode({"q": ep["title"]})
        links.append(f'<a href="{escape(scholar)}">Find the paper on Google Scholar</a>')
    if ep.get("page"):
        links.append(f'<a href="{escape(ep["page"])}">Journal Club episode (free sample)</a>')
    else:
        links.append(f'<a href="{ARCHIVE_URL}">Journal Club episode (members)</a>')
    parts.append("<p>" + " · ".join(links) + "</p>")
    return "\n".join(parts)


def build_rss(episodes: list[dict], papers: dict, self_url: str | None) -> str:
    now = format_datetime(dt.datetime.now(dt.timezone.utc))
    out = [
        '<?xml version="1.0" encoding="UTF-8"?>',
        '<rss version="2.0" xmlns:atom="http://www.w3.org/2005/Atom">',
        "<channel>",
        "<title>Journal Club picks (unofficial)</title>",
        f"<link>{ARCHIVE_URL}</link>",
        "<description>Papers chosen by Journal Club (journalclub.io), one a day, "
        "with links to the original papers. Unofficial feed built from their "
        "public episode list.</description>",
        "<language>en</language>",
        f"<lastBuildDate>{now}</lastBuildDate>",
    ]
    if self_url:
        out.append(f'<atom:link href="{escape(self_url)}" rel="self" type="application/rss+xml"/>')
    for ep in episodes:
        paper = papers.get(ep["id"], {}).get("paper")
        link = (
            f"https://doi.org/{paper['doi']}" if paper and paper.get("doi")
            else ep.get("page") or ARCHIVE_URL
        )
        out += [
            "<item>",
            f"<title>{escape(ep['title'])}</title>",
            f"<link>{escape(link)}</link>",
            f'<guid isPermaLink="false">journalclub-{ep["id"]}</guid>',
            f"<pubDate>{format_datetime(objectid_time(ep['id']))}</pubDate>",
            f"<description>{escape(describe(ep, paper))}</description>",
            "</item>",
        ]
    out += ["</channel>", "</rss>", ""]
    return "\n".join(out)


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--out", default="docs/feed.xml")
    ap.add_argument("--state", default="state.json")
    ap.add_argument("--self-url", default=None)
    ap.add_argument("--no-lookup", action="store_true", help="skip Crossref lookups")
    args = ap.parse_args()

    state_path, out_path = Path(args.state), Path(args.out)
    state = load_state(state_path)
    papers = state.setdefault("papers", {})

    episodes = parse_archive(fetch(ARCHIVE_URL).decode("utf-8", "replace"))
    if not episodes:
        print("No episodes found: the archive page layout may have changed.", file=sys.stderr)
        return 1
    episodes.sort(key=lambda e: e["id"], reverse=True)  # ObjectIds sort by time
    episodes = episodes[:MAX_ITEMS]

    new, found, missed = 0, 0, 0
    for ep in episodes:
        rec = papers.setdefault(ep["id"], {"title": ep["title"], "tries": 0, "paper": None})
        if rec.get("tries") == 0:
            new += 1
        if args.no_lookup or rec.get("paper") or rec.get("tries", 0) >= MAX_LOOKUP_TRIES:
            continue
        try:
            rec["paper"] = lookup_paper(ep["title"])
        except Exception as exc:  # network hiccup: retry next run, don't count it
            print(f"lookup failed for {ep['title']!r}: {exc}", file=sys.stderr)
            continue
        finally:
            time.sleep(1.0)
        rec["tries"] = rec.get("tries", 0) + 1
        found += bool(rec["paper"])
        missed += not rec["paper"]

    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(build_rss(episodes, papers, args.self_url), encoding="utf-8")
    state_path.write_text(json.dumps(state, indent=1, ensure_ascii=False) + "\n", encoding="utf-8")

    matched = sum(1 for e in episodes if papers.get(e["id"], {}).get("paper"))
    print(f"{len(episodes)} episodes in feed ({new} new this run); "
          f"looked up {found + missed} ({found} matched); "
          f"{matched}/{len(episodes)} have a paper link. Wrote {out_path}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
