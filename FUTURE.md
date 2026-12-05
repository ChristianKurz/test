# Future features

Not implemented. Each entry states what it needs and what it would change, so the cost
is visible before starting.

## Roadmap

Ordered by dependency and by measured payoff. Effort is implementation + testing.

| step | work | effort | gain | depends on |
|---|---|---|---|---|
| **A** | solid compression + section offsets | 2.5 d + 0.5 d | `de` **17.1 GB -> ~5.4 GB** (measured 3.2x), section reads decompress ~2 KB not 60 KB | nothing |
| **B** | dump-based builds | 4–5 d + 2 d | `page_id` (stable identity), explicit redirects, `page_props`->QID, `langlinks` | the rendered-HTML source (below) |
| **C** | immutable dated chunk versions | 3–4 d + 1 d | partial updates that lose nothing, safe-to-delete | B |
| **D** | `wikidata.db` + generic infobox | 4–5 d + 1.5 d | one infobox template for every language; authoritative disambiguation | B |
| **E** | vectors in CI, vector hash cache, popularity fallback | 0.5 d / 1 d / 0.5 d | recall; no re-embedding; a second popularity signal | nothing |

```
week 1     A   solid compression + section offsets   -> de 17.1 -> 5.4 GB
week 2     B   dump-based builds                     -> page_id, redirects, QID
week 3-4   C   dated chunk versions   (D's data filtering runs in parallel)
week 4-5   D   wikidata.db + infobox
anytime    E   half-day jobs, slot into CI gaps
```

**Do A first.** It is the only step whose payoff is measured rather than projected, it
needs nothing else, and it takes the corpus below the 9.7 GB of slobs it replaces. It
also turns section reads from a regex over a whole article into a byte-range decompress,
as a by-product of the same offset table.

**One decision before B:** where the rendered HTML comes from. Wikimedia Enterprise's
snapshot needs a free account and API key; the alternative is standing up a MediaWiki to
render the dump, which is a different project shape. Answer that before spending the
week.

## Read this first: dump-based builds gate three other features

A stable article identity is the prerequisite for partial updates, for the generic
Wikidata infobox and for inter-language links. Slobs have no stable id — the page header
follows redirects and historical revisions repeat titles — so identity means MediaWiki's
`page_id`, which only a real dump provides.

```
real dumps (#2)
  |- page_id        -> partial updates, safe-to-delete, cross-chunk fallback  (#1)
  |- page_props     -> page -> QID join                                       (#6)
  '- sitelinks/QID  -> inter-language links                                   (#6)
```

Until #2 lands, the corpus is all-or-nothing: a new build is a new download, and no
chunk can be dropped safely.

## 1. Immutable, dated chunk versions (partial updates without policy)

Chunks are **write-once artefacts identified by their build date**:

```
corpus-de-s01-v1-poprank-20261101.db
corpus-de-s01-v1-poprank-20261201.db
corpus-de-s01-v1-poprank-20270101.db
```

`v1-poprank` is the *contract* (chunking scheme: v1, popularity rank). The date is the
snapshot. A build never rewrites an existing file, only adds a new version.

### How reading resolves an article

Attach every version of a chunk, newest first; the first version containing the article
wins:

```
resolve(article) = newest chunk version whose key set contains it
```

So an article dropped from the newest snapshot is still served from the older file the
user already has. Nothing is lost by updating *some* chunks.

Article identity is the MediaWiki **`page_id`** (from real dumps, see #2), not the
title: titles change, redirects collide, and historical revisions repeat them. Integer
ids make every containment test exact.

### What the user sees

```
$ slobindex status
chunk  1/12  v1-poprank-20261201  (current 20261201)  up to date
chunk  2/12  v1-poprank-20261101  (current 20261201)  1 month behind

$ slobindex versions
chunk 2:
  20270101  498,112 articles  current
  20261201  500,000 articles  1,888 articles absent from 20270101  -> keep
  20261101  499,340 articles  6,540 articles absent from 20270101  -> keep
chunk 3:
  20270101  500,000 articles  current
  20261201  499,000 articles  0 articles absent                 -> safe to delete
```

Each article's provenance is visible while reading (chunk id + version date), so mixing
versions is explicit rather than silent.

### "Safe to delete" is a library-wide containment test

An older version can be removed only when **every article in it exists somewhere else on
disk** — in a newer version of the same chunk, or in any other chunk (an article whose
rank moved out of its interval now lives in a neighbouring one):

```sql
deletable = NOT EXISTS (
  SELECT 1 FROM old_chunk.page_id p
  WHERE NOT EXISTS (SELECT 1 FROM other_chunk.page_id q WHERE q.page_id = p.page_id)
)
```

- an old snapshot whose articles all relocated to other chunks is safe to delete;
- an old snapshot holding articles deleted from Wikipedia — present nowhere else — is
  not, and the listing says how many would be lost and where the rest went:

```
chunk 2 / v1-poprank-20261201   1,888 articles absent from 20261201
                               1,880 also in chunk 1 and chunk 3
                                   8 exist nowhere else   -> deleting loses 8 articles
```

The union is a `NOT EXISTS` over all other chunks' ids: a few seconds at 5 M articles,
which is fine for a deliberate `slobindex versions` action and too slow to run on every
open.

### No drift measurement needed

Because versions are immutable and visible, the "is a partial update or a full download
better?" question is answered by the dates the user can read, not by a policy engine.
There is no local manifest, no content hash, no threshold, and no risk of silently
mixing incompatible chunks: the contract tag (`v1-poprank`) changes whenever the
chunking scheme does, and chunks with different contract tags are never combined.

### What it needs from the builder

- chunk boundaries are **rank intervals** recorded at build time, not byte slices, so
  membership is stable across dumps;
- a per-chunk byte budget with headroom, so a chunk can absorb a few new articles
  without spilling;
- the version string (contract + date) in the filename and in the corpus's `meta`.

## 2. Build from Wikimedia dumps instead of slobs

Slobs are aard2's output, produced by `mwscrape` (fetch a MediaWiki site via its API
into CouchDB) then `mw2slob` (CouchDB pages -> .slob). The important detail: **`mw2slob`
does not parse wikitext** — it consumes the API's server-rendered HTML and reduces it.
That is the same class of input `markup.py` already converts, so replacing slobs does
not mean writing a wikitext parser.

What the dumps add that slobs lack:

| data | slob | dump |
|---|---|---|
| stable page ids | ✗ | ✓ `page.sql` |
| explicit redirects | ✗ (inferred from the page header) | ✓ `redirect.sql` |
| page -> QID | ✗ | ✓ `page_props.sql` |
| inter-language links | ✗ | ✓ `langlinks.sql` |
| rendered HTML | ✓ (reduced by mw2slob) | ✓ (Enterprise snapshot) or wikitext |

**Take rendered HTML, not wikitext.** Then `markup.py` carries over unchanged, no
`mwparserfromhell` dependency is needed, and the per-article cost is the same conversion
we do today. Wikitext remains an option only if we later need source-level structures
(templates, magic words).

**Needs:**
- a dump reader for the small SQL dumps (`page`, `redirect`, `page_props`, `langlinks`),
  replacing the header heuristics in `markup_key`/`aliases`;
- a source of rendered HTML (Wikimedia Enterprise snapshot, or a self-hosted MediaWiki
  rendering the dump);
- `slobread` retires to "read legacy slobs", no longer the build input.

**Gains:** stable `page_id` (unblocks #1), the QID join (unblocks #6), inter-language
links, and the deletion of the header-vs-refs-title heuristic that caused the
`articles != docs` merge bug.

**Open question:** the rendered-HTML source (see the roadmap).

**Not adopting `mwscrape`:** it exists to scrape live wikis into CouchDB for offline
reading, which is the job we are replacing. Its CouchDB detour is extra moving parts.

## 3. Solid per-volume compression

Per-article zstd cannot see cross-article redundancy; a solid stream can. Measured on
one shard of `dewiki`:

| scheme | size |
|---|---|
| per-article zstd-12 + 110 KB dict | 1.462 GB |
| per-article zstd-19 + 256 KB dict | 1.461 GB |
| **solid zstd-19 + 110 KB dict** | **0.457 GB** |
| solid, on 3,000 *real* articles (2.70x) | 18.3 MB -> 6.8 MB |

**3.2x smaller**, because zstd then matches boilerplate across articles the way the
slob's LZMA2-over-bins does. Level and dictionary size barely matter once the stream is
solid.

**Needs:** one solid stream per segment plus a `(key, offset, size)` index; the runtime's
`_decompress` becomes seek-and-frame-decompress (fast — zstd frames are seekable).

**Segment size is a compression question, artifact size is not.** zstd-19's window is
8 MB: the compressor can only match against the previous 8 MB, so any stream larger than
that finds the *same* redundancy. That means an 8 MB stream and a 2 GB stream compress
equally well, and the segment size is free to be chosen for update granularity instead:

| unit | size | why |
|---|---|---|
| solid segment | ~200 MB | 25x the window, so full ratio, and small enough to re-fetch on update |
| CI artifact | a bundle of ~10 segments (~2 GB) | keeps the shard matrix and artifact count sane |
| update unit | one segment (~200 MB) | "update the popular slice" is a few hundred MB, not 2 GB |

Compression is per *segment*; updates replace *segments*. Bundling segments into
artifacts is purely a distribution convenience.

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

## 7. Section-level reading (implemented)

`wiki_read`/`slobindex get` read the whole article, and the 8 KB default truncates about
a third of long articles — which are exactly the popular ones a question targets.

**Done:** `core.sections()` splits markdown on ATX headings; `pick_sections()` returns
the section most matching a query when the article exceeds the budget, and otherwise a
`sections: [{heading, chars}]` list so the caller can pick. `get(..., section=...)` reads
one section by (folded, partial) heading match.

Because it works on the corpus markdown, it needs the corpus, not the slob; `get()`
falls back to the slob text when only an index is present.

**Measured on a real article:** query "römische Kaiser" over `Lactantius` selected
`## Leben` and returned 1,539 chars instead of truncating a longer body.

## 8. Considered and rejected

**Incremental / resumable indexing** (as zim-llm does it). The gain over what we have is
small: the build is already sharded, so a failure costs one job, not the whole run. The
step that *is* expensive — vectors, ~0.35 ms/article — is better served by a
content-hash cache for unchanged articles than by an incremental indexer, and the most
valuable form of incrementality (index only new articles) needs stable `page_id` and is
therefore blocked on #2. A hash cache for vectors is the 1-day version worth doing.

**Chunk-level RAG into a vector store** (zim-llm, wiki-local-mcp, offline-wikipedia-llm
all do this). It duplicates what the FTS index already answers, at the cost of a vector
database per article chunk. Section-level reading (#7) gets the same practical benefit —
fewer tokens, the part that matters — from headings we already store.
