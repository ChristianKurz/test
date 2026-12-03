# Offline Wikipedia for local models

Look up the aard2/kiwix `.slob` Wikipedia dumps on this phone, fully offline,
and hand the text to small local models (NPU llama-server) or any pi model.

```
slobread.py      stdlib-only .slob reader (lzma2/bz2/zlib), no ICU needed
build_index.py   SLOB -> SQLite FTS5 index (titles/aliases + lead text, BM25)
build_vectors.py SLOB-independent: int8 static embeddings (m2v) per article
m2v.py           Model2Vec runtime in numpy (Unigram Viterbi + safetensors)
vector.py        brute-force int8 vector search (chunked matmul, mmap)
wiki.py          CLI: search (title + BM25 + vector, RRF fusion) / get / stats
wiki_tool.py     agent-facing CLI over the link graph: search/map/read/near,
                 every title printed as a ready [Title](url) markdown link
compact.py       shrink an index: zlib lead + contentless FTS (not used yet)
night.sh         unattended pipeline: verify/move slobs, en FTS, en vectors
```

Index layout (`index/`):
- `de.db`, `en.db` — per language: `refs(norm,key,vol,bin,item)` titles/aliases,
  `fts(key,vol,bin,item,text)` article leads (~825 chars) with FTS5 BM25.
  Full article text is NOT stored: it is read on demand from the `.slob`
  (~20 ms per article, one 150 KB lzma2 bin).
- `vec.db` + `vec/<vol>.<shard>.i8` — 256-dim int8 embeddings of
  `title title — lead(160 chars)`, `potion-multilingual-128M` (de+en+101 langs,
  static: 0.35 ms/article to embed).

Usage:

```bash
python3 wiki.py --lang de search "Kunstschule Weimar" -n 5
python3 wiki.py search "theory of relativity" -n 5          # both languages
python3 wiki.py --lang en get "Albert Einstein" --max-chars 14000
python3 wiki.py stats
```

pi tools (extension `~/.pi/agent/extensions/wikipedia-offline/`):
`wiki_search` (optionally inlines full texts), `wiki_read`, `wiki_map`, and a web
fallback (`web_search` DuckDuckGo lite, `web_read`).

Small local models copy what they are shown, so no tool asks the model to build a
URL: every title comes back as a finished `[Title](https://de.wikipedia.org/...)`,
and `wiki_read` ends with a `Quelle (diesen Link ans Ende der Antwort setzen):`
line — qwen3-8b then cites correctly instead of inventing a bare title.

`wiki_read` trims the trailing reference/navbox block (`wiki.trim_refs`) and
defaults to 8000 chars: the NPU models have a 16k context, and a 40k-char read
silently kills the turn. `modelThinkingLevels` in `~/.pi/agent/settings.json`
pins `npu-qwen/qwen3-8b` to thinking-off — with thinking on, qwen occasionally
emits its tool call inside the reasoning block and the turn ends with an empty
answer (2 s vs 5–16 s per call, too).

`wiki_tool.py map` drops the edges an article never mentions and orders the rest
by first mention, so the neighbourhood reads like the article instead of the
alphabet: navbox edges (`Hamburg`, `VIAF`, `Höhe über dem Meeresspiegel`) are
gone, `Tübingen`, `Achalm`, `Echaz` stay.

## Known data bugs in links.db (de 2026-11-01 build)

- `docs.norm` is diacritics-folded, so distinct pages collide and `build_links`
  resolves link text through `norm`: the `Berlín` disambiguation page absorbed
  112,760 inbound links that belong to `Berlin` (which keeps 178). 35,476 norms
  are duplicated. Workaround in `wiki_tool.resolve`: among identical `norm` the
  row with the most *outgoing* links wins (a BKL has 5, Berlin 1567).
- A few titles are not canonical (the 8% mislabelling `verify_links.py` only
  catches with `--slob-dir`). Both need a rebuild, not a query patch.

## Rebuilding

```bash
# one language, resumable per volume, N worker processes
nice -n 15 python3 build_index.py --db index/en.db --lang en --jobs 2 \
    /sdcard/wikipedia/enwiki20261101-vol-0*.slob
# vectors: 2 independent shards, then merge into vec.db
python3 build_vectors.py --db index/en.db --lang en --shards 2 --shard 0
python3 build_vectors.py --db index/en.db --lang en --shards 2 --shard 1
python3 build_vectors.py --db index/en.db --lang en --merge
```

Notes / gotchas:
- `.slob` layout: header at offset 0, then the refs table, then the store at the
  end; a store bin is `[count][count type-ids][len][lzma2 blob]` and the blob is
  `[count item offsets][len+bytes]*`. `slobread.Slob` validates the file size, so
  a partially downloaded file fails fast.
- Multiple files with the same base name (`vol-01`, `vol-02`, ...) are separate
  dumps; each has its own UUID and its own `uri` tag (e.g. `http://de.wikipedia.org`).
- Keep the models' work cheap: 2 worker processes keep the phone lukewarm;
  6 caused thermal throttling. Throughput ~700 rows/s/shard for vectors,
  ~4 GB / 16 min for FTS with 2 workers.
- Aard2 deep links: its `ExternalArticleActivity` accepts
  `http://localhost/slob/<slob-uuid>/<key>` and `SEND`/`PROCESS_TEXT` text, but it
  registers no `http(s)` VIEW filter, so plain wikipedia URLs cannot be routed to
  it by Android. Aard2 must have the current files in its dictionary list for the
  `localhost/slob/...` form to resolve (otherwise it shows "Nothing found").

## links.db maintenance (2026-12-03)

The live DB (`~/de/links.db`) has been deduplicated and backfilled in place.
Both steps are resumable and were run incrementally on the phone:

| Script | What | Runtime |
|---|---|---|
| `~/de/dedupe_a.py` | drop 39,029 duplicate `docs` rows + their edges | 196 s |
| `~/de/fill_slug.py` | backfill `docs.slug` from the page header | 992 s |

State files: `~/de/dedupe_state.json`, `meta('slug_hi')`. `drop_ids.txt` holds
the dropped ids. Backup of the pre-fix DB: `~/de/links.db.bak`.

Result: 3,202,844 → 3,162,815 docs, 141,166,896 → 136,508,636 edges,
0 duplicate keys, slug coverage 3,162,812/3,162,815, `quick_check ok`.

Query-side fixes (`wiki_tool.py`):
- `resolve()` prefers an **exact key match** over the most-out-links heuristic,
  so `Berlin` no longer returns the `Berlín` disambiguation page.
- `cmd_search()` ranks exact title → case variant → prefix match.
- `doc_link(con, id, key, lang)` emits the stored slug, so URLs carry literal
  diacritics (`/wiki/Tübingen`, not `/wiki/T%C3%BCbingen`).

Build-side (`build_links.py`): `docs.slug` column + `article_slug()`, with an
`ALTER TABLE` migration so a build can resume on an older DB.

## CI build — what changed for correctness (2026-12-03)

`build_links.py` now enforces **one title = one doc** (`dedupe_docs`): Aard2
keeps historical revisions in separate (bin,item) slots, so vol-03 alone carries
"Ibrahim Ibrahim (Aktivist)" 73× and "Patrick Stewart" 60×. Every extra copy
split the inbound edges. Measured on vol-03: 21,598 docs culled in 7.3 s at
139 MB peak, leaving 0 duplicate titles.

Deliberately **not** done on the phone: the full 3-volume build. Cost measured
here: ~17 min per volume at ~186 doc/s plus ~10 min of slob download, and the
edges index needs ~2 GB RSS — which is what killed earlier phone builds.

New guards, all cheap:
- `preflight.py` — runs in CI **before** the build. Catches regex group swaps,
  INSERT/schema arity mismatches, a missing `--drop-navboxes` wiring. ~2 s.
- `build_links.py --drop-navboxes` — skips authority-control/metadata targets.
  Worth **2.9%** of edges, not the ~40% first assumed: the top 300 inbound
  targets are only 10.7% of the graph, so the DB size is inherent to dewiki.
- Separate `pass1:<vol>` and `pass2_hi` marks; a stale `pass2_hi` with no
  pass-1 state is ignored instead of skipping every doc below it.
- `verify_links.py` now fails on duplicate keys, checks slug coverage and
  malformed slugs, and asserts referential integrity (no edge may point at a
  removed doc). Id gaps are expected after dedupe.
