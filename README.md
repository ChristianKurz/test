# Offline Wikipedia search for local models

Searches aard2/kiwix `.slob` Wikipedia dumps entirely offline and hands the text to
local models (NPU llama-server via pi) or any other client.

Ships as three layers:

```
slobindex/            the lookup engine (stdlib + numpy), no pi dependency
  core.py             title + BM25 + vector ranking (RRF), article reads
  hints.py            disambiguation / redirects / see_also / hatnote per hit
  langs.py            which languages are indexed
  serve.py            warm worker: one JSON request per line
  cli.py              slobindex search|get|hints|langs|serve|build-bkl
  build/bkl.py        one-time disambiguation-page set
build_index.py        search index builder (stdlib only)
build_links.py        link graph builder
build_indexes.py      index the finished link graph
build_vectors.py      int8 embedding shards (local builds; not in CI yet)
verify_links.py       integrity + canonical-title checks
smoke_test.py         end-to-end acceptance checks against a built index
.github/workflows/    CI that builds links + search index (de first, en manual)
fetch_artifacts.py    pull + verify build artifacts onto the device
extensions/           thin client; owns the prompt guidelines, not the lookup
```

## Data

Two SQLite files per language. Nothing is stored twice.

**`index/<lang>.db`** — search index, built by `build_index.py`

| table | contents |
|---|---|
| `refs(norm, key, vol, bin, item)` | every title + alias, `norm` casefolded for lookup |
| `fts5(key, vol, bin, item, text)` | contentless: holds the terms, not the text |
| `art(key, vol, bin, item, snippet)` | shadow table: 1,500-char readable lead |
| `meta(name, value)` | `lang:`, `complete:`, `built:`, `schema` per volume |

Full article text is never stored; `get` reads it from the `.slob` on demand
(~20 ms, one lzma2 bin).

**`<lang>/links.db`** — link graph, built by `build_links.py` + `build_indexes.py`

| table | contents |
|---|---|
| `docs(id, key, norm, vol, bin, item, lat, lon, slug)` | one row per article |
| `edges(src, dst)` | wikilinks between docs |
| `aliases(norm, doc, key)` | redirects and surface forms → doc |
| `lead(doc, text)` | first 240 chars, used for gloss/stop-word detection |

The link graph is what makes redirects (`Kalibration → Kalibrierung`), disambiguation
pick-lists and neighbourhoods (`wiki_map`) single indexed queries instead of page fetches.

**`index/vec.db` + `index/vec/<vol>.<shard>.i8`** — 256-dim int8 static embeddings
(model2vec, multilingual), brute-force scanned and optional with `--no-vec`. Built
locally by `build_vectors.py`; CI does not produce them yet, so a CI index answers from
title + BM25 only.

## Usage

```bash
slobindex --lang de search "Bauhaus" -n 5
slobindex --lang de get "Bauhaus" --max-chars 4000
slobindex --lang de hints "Kalibrierung"
slobindex langs
slobindex serve                      # warm worker for a host
```

From python:

```python
from slobindex.core import search
from slobindex.hints import hints
search("Bauhaus", "de", 5)           # lang is the caller's decision, never guessed
hints("Kalibrierung", "de")          # {'disambiguation': True, 'see_also': [...]}
```

`--lang` selects one index. An unknown language is reported as such — never a quiet
fallback to another language. With no language, every index is searched and the ranker
decides.

## Build

CI does this; runners have the RAM and disk the build needs (`edges` alone wants ~2 GB).

```bash
# manually, one language
python3 -m slobindex.build.fetch_slobs --lang de --dump 20261101 --dest /tmp/slobs
slobindex-build-links --db /tmp/links.db --lead-chars 1500 --no-throttle /tmp/slobs/*.slob
python3 -m slobindex.build.build_indexes --db /tmp/links.db
slobindex-build-index --db /tmp/index.db --lang de --jobs 8 --lead 1500 /tmp/slobs/*.slob
python3 -m slobindex.build.verify_links --db /tmp/links.db --lang de --slob-dir /tmp/slobs --sample 300
SLOBINDEX_DATA=/tmp slobindex-smoke --lang de
```

`.github/workflows/build-index.yml` runs exactly that and uploads chunked artifacts
plus a `MANIFEST.txt` with per-file sha256. On the device:

```bash
export GITHUB_TOKEN=...              # token with actions:read
slobindex fetch-artifacts --list
slobindex fetch-artifacts --latest  # downloads, reassembles, verifies sha256
```

## Client

`extensions/wikipedia-offline/` exposes `wiki_search`, `wiki_read`, `wiki_map` and a web
fallback (`web_search`, `web_read`). It calls the engine's `serve` worker, so a query
costs no interpreter start.

Where the two halves meet:

- **Engine decides facts:** which languages exist, which hits rank where, whether a page
  is a disambiguation stub, which surface forms redirect to a title.
- **Model decides language:** it passes `lang`; the engine never guesses.
- **Client carries behaviour:** `promptGuidelines` tell the model that a hit list is a
  shortlist to judge, to re-query when scores are flat, and to cite rather than paste.

Every title in tool output is printed as a finished `[Title](https://…)` link, so no tool
relies on the model to build a URL.

## Layout on disk

```
/sdcard/wikipedia/<lang>wiki<dump>-vol-NN.slob   source dumps
~/pi/slobwiki/index/<lang>.db                    search index
~/pi/slobwiki/index/vec/                         vector shards
~/pi/slobwiki/index/cache/<lang>.sqlite          disambiguation set
~/<lang>/links.db                                link graph
```

Override with `SLOBINDEX_DATA`, `SLOB_DIR`, `LINKS_DB`.

## Known limitations

- `docs.norm` is diacritics-folded, so `Berlín` and `Berlin` collide; `aliases` and the
  query side resolve by exact `key` first, but a rebuild should key on `key`.
- Vectors are an optional pass; `--no-vec` is 3-4× faster with slightly worse recall on
  fuzzy queries.
- `wiki_map` needs the language's `links.db`; without one only search and read work.

Wikipedia text is CC BY-SA. The indexes and link graphs are derived works and carry the
same licence.

## Markdown corpus (experimental)

`build_markdown.py` converts a slob volume into one SQLite file of markdown, and
`serve_markdown.py` browses it in a browser.

```bash
slobindex-build-markdown --db corpus.db --lang de /sdcard/wikipedia/dewiki*-vol-*.slob
slobindex-viewer --db corpus.db --port 8080 --host 0.0.0.0
```

What the conversion keeps — the things a reader needs and the slob carries:
headings (`##`), nested lists (`-`), tables as GFM pipe tables (the `Basisdaten`
infobox grid included), image links with captions, footnote markers, and relative
internal links. What it drops: the per-article `a2-article-header` table of
contents, stylesheet `<link>`s, parsoid `data-mw-*` attributes and
`Vorlage:/Template:` maintenance strings.

Compression is **zstd with a per-language dictionary** (110 KB, trained from the
volume and stored in the `dict` table, so the corpus is self-contained). Level 12:
19 buys 3.7 % size for 64 % more time.

Measured on 400 real articles of dewiki20261101-vol-03 (15.45 MB of source markup):

| what | size | vs html |
|---|---|---|
| raw html | 15.45 MB | 1.00 |
| raw markdown | 6.47 MB | 0.42 |
| html + lzma2 (what a `.slob` holds) | 2.79 MB | 0.181 |
| **markdown + zstd-12 + dict** | **1.78 MB** | **0.115** |
| markdown + lzma2, no dictionary | 2.09 MB | 0.135 |

So the win is **1.57x over the slob**, and it comes from dropping markup, not from the
codec: on identical input lzma2 and zstd-19 differ by 4 %. lzma2 is not used because
it decompresses at ~60 MB/s against zstd's ~1.4 GB/s — the viewer opens an article per
click — and because a shared dictionary beats a stronger codec on 20 KB rows
(1.78 vs 2.09 MB).

The corpus does **not** replace the search index or the link graph; it sits beside them.
For `de` the stack is roughly: slobs 9.7 GB, corpus ~10 GB, `index/de.db` 5.3 GB,
`links.db` 4.8 GB.

The viewer is read-only: `/`, `/search?q=`, `/a/<slug>`, `/raw/<slug>`, `/health`.

## Images (optional second database)

Images stay out of the corpus: text ships with the index, pictures are bulk. They go
into `images.db`, keyed by the URL's stable part (thumbnail size and tracking query
stripped, so one picture referenced at 120px and 330px is stored once).

```bash
slobindex-images --corpus corpus.db --images images.db --workers 2
slobindex-viewer --db corpus.db --images images.db --port 8080 --host 0.0.0.0
```

With `--images`, the viewer rewrites every `<img src>` to `/img/<key>` and serves the
bytes straight from the SQLite file with a one-year immutable cache header; the original
URL is kept in `data-orig`. Without the DB the page falls back to the remote URLs.

```sql
images(url_key TEXT PRIMARY KEY, url, mime, width, height, bytes BLOB)
meta(name, value)
```

Wikimedia rate-limits bots (HTTP 429), so the fetcher uses two workers, backs off and
retries, and skips keys it already has. `.github/workflows/fetch-images.yml` runs the
same thing in CI against a `corpus-<lang>` artifact.

## CI

| workflow | what | artifacts |
|---|---|---|
| `build-index.yml` | links graph + search index per language | `wiki-<lang>-<dump>` |
| `build-corpus.yml` | markdown corpus per language (de + en matrix) | `corpus-<lang>` |
| `fetch-images.yml` | optional images.db for a corpus | `images-<lang>` |

`build-corpus` runs `de` and `en` in one matrix with `fail-fast: false`, and fails the
job on a structural regression (headings < 90 %, tables < 35 %, links < 90 % of the
sampled articles) so a broken corpus is never uploaded.

Images are not part of the corpus. The viewer degrades in three steps: no `images.db`
→ remote URLs everywhere; image not in the DB → that one stays remote; `/img/<key>`
miss → 302 to the original URL carried in `?u=`.

## Development

```bash
uv pip install -e ".[all]"      # or: pip install -e ".[build,viewer]"
ruff check . && ty check        # lint + types (both clean)
pytest                          # 23 tests, ~0.4 s
```

The test suite uses tiny fixtures (`tests/fixtures.py`) and never touches the real
index, the link graph or a `.slob`, so it stays sub-second. `tests/conftest.py`
redirects `INDEX_DIR`, `LINKS_DB`, `HOME` and the vector store into `tmp_path`;
without that the suite silently read the 4.8 GB graph and took 18 s.
