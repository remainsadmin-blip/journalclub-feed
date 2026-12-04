# Journal Club picks — unofficial RSS feed

Journal Club (journalclub.io) has no public feed. This builds one from
their public episode list at https://journalclub.io/episodes: one item per
paper they pick, dated from the episode's id, with the paper's DOI link,
journal, authors and abstract looked up on Crossref.

- `build_feed.py` — the builder (Python standard library only)
- `docs/feed.xml` — the feed
- `state.json` — cache of Crossref lookups, so each paper is looked up once
- `.github/workflows/build.yml` — rebuilds the feed daily on GitHub and
  serves it with GitHub Pages from `docs/`

Plain-language summaries: when the repo secret `ANTHROPIC_API_KEY` is set,
each paper also gets a summary written by Claude (Opus 5.5) from its abstract:
a one-line takeaway, a short explanation, why it matters, how it could be used,
jargon explained, and a caveat. Each paper is summarised once and cached in
`state.json` (about $0.02 per paper). Every matched paper also gets a
"Free to read" link from OpenAlex where one exists.

Run by hand:

```bash
python3 build_feed.py --out docs/feed.xml --state state.json
```

Notes:
- Only titles are public; the explanations stay behind Journal Club's paywall.
- If Crossref can't match a title (about 4% of them), the item links to a
  Google Scholar search instead.
- If Journal Club changes the archive page layout the script exits with
  "No episodes found" and the feed stops updating until the parser is fixed.
