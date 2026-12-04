#!/usr/bin/env python3
"""Build an RSS feed of the papers Journal Club (journalclub.io) picks.

Journal Club has no public feed, but its episode archive page lists every
episode title publicly. This script:

  1. reads https://journalclub.io/episodes
  2. takes each episode's id, title and (for free samples) its page link
  3. dates each episode from its id (a MongoDB ObjectId, whose first
     4 bytes are the time it was created)
  4. looks each title up on Crossref for the paper's DOI, journal,
     authors and abstract
  5. asks OpenAlex for a missing abstract and for a free-to-read link
  6. if ANTHROPIC_API_KEY is set, has Claude write a plain-language
     summary of each paper from its abstract (who it's for, why it
     matters, how it could be used, jargon explained)
  7. writes an RSS 2.0 feed

Everything looked up or written is cached in state.json, so each paper is
handled once. Usage:

  python3 build_feed.py --out docs/feed.xml --state state.json \
      [--self-url https://example.github.io/journalclub-feed/feed.xml]

Summaries need the `anthropic` package (pip install anthropic) and an
ANTHROPIC_API_KEY; without them the feed is built without summaries.
"""

from __future__ import annotations

import argparse
import datetime as dt
import difflib
import html
import json
import os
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
OPENALEX = "https://api.openalex.org/works"
MAX_ITEMS = 200          # newest N episodes kept in the feed
MAX_LOOKUP_TRIES = 3     # give up on a title Crossref can't match after this
MATCH_THRESHOLD = 0.90   # title similarity needed to accept a Crossref hit
SUMMARY_MODEL = "claude-opus-5-5"
MAX_SUMMARIES_PER_RUN = 200

FIELDS = [
    "Health & medicine", "Biology & life sciences", "Chemistry & materials",
    "Physics & astronomy", "Earth, climate & environment", "Engineering & robotics",
    "Computing & AI", "Security & privacy", "Energy", "Education",
    "Society & economics", "Other",
]

CARD_RE = re.compile(
    r'<tr class="episode-card" data-episode-id="([0-9a-f]{24})">(.*?)</tr>',
    re.S,
)
TITLE_RE = re.compile(r"<td[^>]*>(.*?)</td>", re.S)
HREF_RE = re.compile(r'href="(/episodes/[^"]+)"')
TAG_RE = re.compile(r"<[^>]+>")


# ---------------------------------------------------------------- fetching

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


def strip_heading(abstract: str) -> str:
    """Drop the 'Abstract' heading that publishers often leave in the text."""
    return re.sub(r"^(abstract|summary)\b[\s:.\-—]*", "", abstract, flags=re.I)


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


# ------------------------------------------------------------ paper lookup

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


def enrich_openalex(paper: dict) -> None:
    """Add a free-to-read link, and the abstract if Crossref had none."""
    url = f"{OPENALEX}/https://doi.org/{urllib.parse.quote(paper['doi'])}?" + urllib.parse.urlencode(
        {"select": "open_access,abstract_inverted_index"}
    )
    try:
        data = json.loads(fetch(url))
    except urllib.error.HTTPError as exc:
        if exc.code == 404:      # OpenAlex doesn't know this DOI
            paper["openalex"] = "missing"
            return
        raise
    oa = data.get("open_access") or {}
    paper["is_oa"] = bool(oa.get("is_oa"))
    paper["oa_url"] = oa.get("oa_url")
    inv = data.get("abstract_inverted_index")
    if inv and not paper.get("abstract"):
        words = sorted((pos, word) for word, positions in inv.items() for pos in positions)
        paper["abstract"] = " ".join(w for _, w in words)
    paper["openalex"] = "done"


# --------------------------------------------------------------- summaries

SUMMARY_SYSTEM = """You explain new research papers to a curious, educated reader \
who is not a specialist in the paper's field. You are given a paper's title, \
journal and abstract. Write in plain English: short sentences, everyday words, \
no unexplained jargon, no hype.

Stay strictly within what the abstract supports. Do not invent results, numbers, \
datasets, code releases or tools that the abstract does not mention. If the \
abstract is vague about something, say less rather than guess. Practical uses \
should be realistic applications of the paper's idea, phrased as possibilities \
("could help...", "might let..."), naming who would use it."""

SUMMARY_SCHEMA = {
    "type": "object",
    "properties": {
        "field": {"type": "string", "enum": FIELDS},
        "one_liner": {
            "type": "string",
            "description": "One sentence, max ~25 words: what the researchers did and found.",
        },
        "plain_summary": {
            "type": "string",
            "description": "2-4 sentences explaining the problem, what they did, and what they found.",
        },
        "why_it_matters": {
            "type": "string",
            "description": "1-2 sentences on why anyone outside the field might care.",
        },
        "practical_uses": {
            "type": "array",
            "items": {"type": "string"},
            "description": "2-3 concrete ways this could be used, each naming who would use it.",
        },
        "jargon": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "term": {"type": "string"},
                    "meaning": {"type": "string"},
                },
                "required": ["term", "meaning"],
                "additionalProperties": False,
            },
            "description": "Up to 3 technical terms from the title or abstract, each explained in one short phrase.",
        },
        "caveat": {
            "type": "string",
            "description": "One sentence on a limitation or open question, or an empty string if the abstract gives no basis for one.",
        },
    },
    "required": ["field", "one_liner", "plain_summary", "why_it_matters",
                 "practical_uses", "jargon", "caveat"],
    "additionalProperties": False,
}


def make_client():
    """Return an Anthropic client, or None if summaries can't be written."""
    if not os.environ.get("ANTHROPIC_API_KEY"):
        return None
    try:
        import anthropic
    except ImportError:
        print("ANTHROPIC_API_KEY is set but the anthropic package isn't installed; "
              "skipping summaries (pip install anthropic).", file=sys.stderr)
        return None
    return anthropic.Anthropic()


def summarize(client, title: str, paper: dict) -> dict | None:
    prompt = (
        f"Title: {title}\n"
        f"Journal: {paper.get('journal') or 'unknown'}"
        f"{' (' + str(paper['year']) + ')' if paper.get('year') else ''}\n\n"
        f"Abstract:\n{strip_heading(paper['abstract'])}"
    )
    response = client.beta.messages.create(
        model=SUMMARY_MODEL,
        max_tokens=16000,
        betas=["server-side-fallback-2026-07-01"],
        fallbacks="default",       # if the model declines, the API retries on a fallback model
        output_config={
            "effort": "medium",
            "format": {"type": "json_schema", "schema": SUMMARY_SCHEMA},
        },
        system=SUMMARY_SYSTEM,
        messages=[{"role": "user", "content": prompt}],
    )
    if response.stop_reason != "end_turn":
        print(f"no summary for {title!r}: stop_reason={response.stop_reason}", file=sys.stderr)
        return None
    text = next(b.text for b in response.content if b.type == "text")
    summary = json.loads(text)
    summary["model"] = response.model
    summary["written"] = dt.date.today().isoformat()
    return summary


# ----------------------------------------------------------------- the feed

def load_state(path: Path) -> dict:
    if path.exists():
        return json.loads(path.read_text())
    return {"papers": {}}


def describe(ep: dict, paper: dict | None, summary: dict | None) -> str:
    parts = []
    if summary:
        parts.append(f"<p><b>{escape(summary['one_liner'])}</b></p>")
        parts.append(f"<p>{escape(summary['plain_summary'])}</p>")
        parts.append(f"<p><b>Why it matters:</b> {escape(summary['why_it_matters'])}</p>")
        if summary.get("practical_uses"):
            uses = "".join(f"<li>{escape(u)}</li>" for u in summary["practical_uses"])
            parts.append(f"<p><b>How it could be used:</b></p><ul>{uses}</ul>")
        if summary.get("jargon"):
            terms = "".join(
                f"<li><b>{escape(j['term'])}</b>: {escape(j['meaning'])}</li>"
                for j in summary["jargon"]
            )
            parts.append(f"<p><b>Jargon:</b></p><ul>{terms}</ul>")
        if summary.get("caveat"):
            parts.append(f"<p><b>Keep in mind:</b> {escape(summary['caveat'])}</p>")
        parts.append("<p><small><i>Plain-language summary written by AI from the "
                     "paper's abstract, not the full paper. Check the paper "
                     "before relying on it.</i></small></p>")
        parts.append("<hr/>")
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
    links = []
    if paper and paper.get("doi"):
        links.append(f'<a href="https://doi.org/{escape(paper["doi"])}">Read the paper</a>')
        if paper.get("is_oa") and paper.get("oa_url"):
            links.append(f'<a href="{escape(paper["oa_url"])}">Free to read</a>')
    else:
        scholar = "https://scholar.google.com/scholar?" + urllib.parse.urlencode({"q": ep["title"]})
        links.append(f'<a href="{escape(scholar)}">Find the paper on Google Scholar</a>')
    if ep.get("page"):
        links.append(f'<a href="{escape(ep["page"])}">Journal Club episode (free sample)</a>')
    else:
        links.append(f'<a href="{ARCHIVE_URL}">Journal Club episode (members)</a>')
    parts.append("<p>" + " · ".join(links) + "</p>")
    if paper and paper.get("abstract"):
        abstract = strip_heading(paper["abstract"])
        if len(abstract) > 1500:
            abstract = abstract[:1500].rsplit(" ", 1)[0] + "…"
        parts.append(f"<p><b>Original abstract:</b> {escape(abstract)}</p>")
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
        "explained in plain language with links to the original papers. "
        "Unofficial feed built from their public episode list.</description>",
        "<language>en</language>",
        f"<lastBuildDate>{now}</lastBuildDate>",
    ]
    if self_url:
        out.append(f'<atom:link href="{escape(self_url)}" rel="self" type="application/rss+xml"/>')
    for ep in episodes:
        rec = papers.get(ep["id"], {})
        paper, summary = rec.get("paper"), rec.get("summary")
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
        ]
        if summary:
            out.append(f"<category>{escape(summary['field'])}</category>")
        out += [
            f"<description>{escape(describe(ep, paper, summary))}</description>",
            "</item>",
        ]
    out += ["</channel>", "</rss>", ""]
    return "\n".join(out)


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--out", default="docs/feed.xml")
    ap.add_argument("--state", default="state.json")
    ap.add_argument("--self-url", default=None)
    ap.add_argument("--no-lookup", action="store_true", help="skip Crossref/OpenAlex lookups")
    ap.add_argument("--max-summaries", type=int, default=MAX_SUMMARIES_PER_RUN,
                    help="most summaries to write this run (0 to skip)")
    args = ap.parse_args()

    state_path, out_path = Path(args.state), Path(args.out)
    state = load_state(state_path)
    papers = state.setdefault("papers", {})

    def save() -> None:
        state_path.write_text(json.dumps(state, indent=1, ensure_ascii=False) + "\n", encoding="utf-8")

    episodes = parse_archive(fetch(ARCHIVE_URL).decode("utf-8", "replace"))
    if not episodes:
        print("No episodes found: the archive page layout may have changed.", file=sys.stderr)
        return 1
    episodes.sort(key=lambda e: e["id"], reverse=True)  # ObjectIds sort by time
    episodes = episodes[:MAX_ITEMS]

    # 1. Crossref: find each paper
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

    # 2. OpenAlex: free-to-read links and missing abstracts
    for ep in episodes:
        paper = papers[ep["id"]].get("paper")
        if args.no_lookup or not paper or not paper.get("doi") or paper.get("openalex"):
            continue
        try:
            enrich_openalex(paper)
        except Exception as exc:
            print(f"OpenAlex failed for {ep['title']!r}: {exc}", file=sys.stderr)
        time.sleep(0.2)
    save()

    # 3. Claude: plain-language summaries (newest first, once per paper)
    client = make_client() if args.max_summaries > 0 else None
    written = 0
    if client is None and args.max_summaries > 0:
        print("No ANTHROPIC_API_KEY: building the feed without summaries.", file=sys.stderr)
    for ep in episodes if client else []:
        if written >= args.max_summaries:
            break
        rec = papers[ep["id"]]
        paper = rec.get("paper")
        if rec.get("summary") or not paper or not paper.get("abstract"):
            continue
        try:
            rec["summary"] = summarize(client, ep["title"], paper)
        except Exception as exc:
            print(f"summary failed for {ep['title']!r}: {exc}", file=sys.stderr)
            continue
        if rec["summary"]:
            written += 1
            save()   # keep progress if a long backfill is interrupted

    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(build_rss(episodes, papers, args.self_url), encoding="utf-8")
    save()

    def count(pred) -> int:
        return sum(1 for e in episodes if pred(papers.get(e["id"], {})))

    print(f"{len(episodes)} episodes in feed ({new} new this run); "
          f"looked up {found + missed} ({found} matched); "
          f"{count(lambda r: r.get('paper'))} have a paper link, "
          f"{count(lambda r: (r.get('paper') or {}).get('abstract'))} an abstract, "
          f"{count(lambda r: (r.get('paper') or {}).get('is_oa'))} free to read, "
          f"{count(lambda r: r.get('summary'))} a plain-language summary "
          f"({written} written this run). Wrote {out_path}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
