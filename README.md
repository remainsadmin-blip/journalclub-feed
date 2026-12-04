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
