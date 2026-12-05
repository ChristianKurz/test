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

## 6. Wikipedia-style infoboxes from Wikidata, one template for all languages

Real Wikipedia infoboxes are *per-language wikitext templates* (`{{Infobox Person}}` on
de, `{{Infobox person}}` on en) that pull fields from Wikidata. We cannot reproduce
those. A single generic template can: read the QID, take a fixed set of properties,
and label each row with the property's multilingual label.

**Lossy, deliberately:** no per-wiki styling, no local overrides, no infobox images /
captions, no rare properties. Kept: the facts (population, area, coordinates, dates),
rendered identically in every language from one code path.

**Dependency chain (this is the expensive part):**

```
real dumps (#2)  ->  page_props.sql.gz   (page title -> QID, per wiki)
                 ->  wikidata.db         (QID -> filtered statements + labels)
                 ->  generic infobox renderer (ours, not wikitext)
```

Slobs have no `page_props`, so without #2 the only join is title matching, which is
fragile (titles differ from labels, redirects, etc.).

### Data reduction — 43.8 GB is not the number to build against

`latest-truthy.nt.bz2` is 43.8 GB with ~123 M entities and ~1.65 B statements. We need
a few MB of facts per article, so every reduction below is a filter applied **while
streaming** (never materialise the whole file):

1. **Start from `latest-truthy`, not `latest-all`** — truthy drops references and
   qualifiers: 197.8 GB → 43.8 GB, a 4.5x cut for data we would never render.
2. **Keep only QIDs that a corpus actually has.** The join key set is the ~5 M articles
   in `de` (or the union of the languages we build), not all 123 M entities. Filtering
   by QID from `page_props` cuts by roughly an order of magnitude.
3. **Keep only the properties an infobox uses** — a fixed allowlist of ~15–20:
   P31 (instance of, also gives disambiguation Q4167410), P625 (coords), P1082
   (population), P2046 (area), P571/P576 (founded/dissolved), P17 (country), P131
   (admin unit), P1376 (capital), P6 (head of government), P19/P20 (birth/death place),
   P106 (occupation), P18 (image), P856 (website). Everything else is dropped at ingest.
4. **Sitelinks, not labels, for inter-language** — the sitelink map (QID -> per-wiki
   title) is a few bytes per language per item and answers "what is this article called
   in `en`" directly. Keep sitelinks only for languages we build.
5. **Coordinates and numbers, not values with units** — store `P625` as two REALs and
   `P1082` as INTEGER rather than a serialised value node, which removes the value-node
   overhead from the `.nt` line.
6. **One build, shared by every language** — `wikidata.db` is language-independent
   (labels are a `labels(qid, lang, text)` table), so `de` and `en` corpora attach the
   same file and it is updated independently of the corpora.

Expected: a filtered `wikidata.db` in the low single-digit GB, versus 43.8 GB raw —
the exact size depends on how many of the allowlisted properties the covered articles
carry, and should be measured on a sample before committing to the pipeline.

**Also pays off two things we work around today:** authoritative disambiguation
membership (`P31 = Q4167410`) replaces the BKL heuristics, and inter-language links
replace per-language title guessing.
