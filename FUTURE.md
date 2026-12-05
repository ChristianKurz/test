# Future features

Not implemented. Each entry states what it needs and what it would change, so the cost
is visible before starting.

## 1. Partial updates (swap one chunk, keep the rest)

A user with all chunks downloaded wants a new dump. Ideally they re-download only the
most-popular chunk(s) and keep the tail.

**Blocked by identity.** `docs.id` is a dense counter assigned at merge time, and
`edges` stores `(src_id, dst_id)`. One new article at the head shifts every subsequent
id, so a swapped chunk silently re-points the whole graph.

**Needs:**
- a stable id: `page_id` from real dumps, or the title itself (no counter at all);
- `edges` keyed by title pairs, resolved at read time;
- `articles`/`fts` joined on `key` instead of rowid (this also deletes `fts_stage` and
  the merge-time rowid rebuild);
- chunk files that stay independent — the current `merge_corpus` concatenation becomes
  optional, for users who want a single file.

**Pays off more with popularity ordering:** the head chunk changes most between dumps,
the tail barely changes.

## 2. Build from Wikimedia dumps instead of slobs

Slobs are aard2's pre-rendered, reduced HTML. They lack data a dump has:

| data | slob | dump |
|---|---|---|
| inter-language links | ✗ | ✓ `langlinks.sql` |
| wikitext source | ✗ | ✓ |
| explicit redirects | ✗ (inferred from the page header) | ✓ `redirect.sql` |
| stable page ids | ✗ | ✓ `page.sql` |
| disambiguation membership | heuristic | ✓ explicit |

**Needs:** a wikitext→markdown parser (`mwparserfromhell`); a dump reader replacing
`slobread` at build time. `slobindex/build/markup.py` carries over largely unchanged.

**Gains:** inter-language links (a real feature for multi-language corpora), and it
deletes the header-vs-refs-title heuristics that caused the `articles != docs` bug.

## 3. Solid per-volume compression

Per-article zstd cannot see cross-article redundancy; a solid stream can. Measured on
one shard of `dewiki`:

| scheme | size |
|---|---|
| per-article zstd-12 + 110 KB dict | 1.462 GB |
| per-article zstd-19 + 256 KB dict | 1.461 GB |
| **solid zstd-19 + 110 KB dict** | **0.457 GB** |

**3.2x smaller**, because zstd then matches boilerplate across articles the way the
slob's LZMA2-over-bins does. Level and dictionary size barely matter once the stream is
solid.

**Needs:** one solid stream per chunk plus a `(key, offset, size)` index; the runtime's
`_decompress` becomes seek-and-frame-decompress (fast — zstd frames are seekable).
Chunk size above ~8 MB (the level-19 window) buys no further ratio, so the existing
per-shard unit (~2–3 GB) is already right.

**Expected:** `de` 17.1 GB → ~5.4 GB, below the 9.7 GB of slobs.

## 4. Semantic search in CI

`build_vectors` produces the int8 vectors and `core.search` uses them behind
`use_vectors`, but no workflow runs it, so CI corpora answer from title + BM25 only.

**Needs:** a `build_vectors` step in `build-corpus.yml` (or a follow-up job) emitting
`vec.db` + `vec/*.i8` alongside the corpus.

## 5. Popularity: source beyond pageviews

Currently `fetch_pageviews` reads the monthly `pageview_complete` bz2. Alternatives:
inbound link count from the dump (zero external dependency, rougher signal).
