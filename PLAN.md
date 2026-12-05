# Implementation plan

Concrete, ordered, with exit criteria. This replaces the free-form roadmap; the
per-feature detail stays in the `## N.` sections below.

## Decisions locked in (2026-12-05)

- **Converter = pandoc**, `wikitext -> markdown`, replacing `mw2slob`'s rendered-HTML path
  and `markup.py`. Verified on 5 articles: math survives when `<math>` is present (215
  `$` in Kreis), coordinates/templates are dropped (acceptable — they move to Wikidata).
- **Math is contract**: an article with `<math>` must produce `$…$`; prose-math articles
  (Einstein) stay prose. A pre-clean handles malformed `<ref>` (the Pythagoras crash) and
  an unclosed table at EOF (which makes pandoc abandon the article).
- **Pandoc does not lose formulas** — verified against its own AST: `Math` nodes carry
  `\color`/`\tfrac` verbatim, and plain `-t markdown+tex_math_dollars` emits them. The
  two real differences are *whitespace* (an intra-formula newline becomes a space) and
  *templates* (`{{nowrap|<math>…</math>}}` is emitted as a raw mediawiki span, and
  unparseable nested math is escaped into the output as literal `<math>`). Both are
  handled: templates are unwrapped, and leaked `<math>` triggers the verbatim passthrough.
  Result on Kreis: 413/413 formulas delivered.

- **Measured on 15 fresh math articles (4,865 `<math>` tags):** 38 formulas absent, and
  **all 38 are inside `<ref>` footnotes**, which we deliberately do not render. Body-text
  loss is **0**. Before the HTML-comment fix it was 829 / 17.04 % — one article
  (Goldener Schnitt) was abandoned whole, losing 797 formulas because of a comment in a
  `{|` opener.
- **Pandoc bug found, and confirmed unfixed upstream:** `{| class="x"<!-- note -->` →
  `unexpected ' '`; pandoc never enters table mode and reports "unexpected end of input"
  at EOF, abandoning the article. **Reported as [jgm/pandoc#12189]** (#8110 covered only the
`|-` variant); upstream fixed only the
  `|-` variant (commit `f637ccd`, 2022-07-28) — `tableStart` on `main` still has no comment
  skipping, and 3.14 is the latest release. So `clean()` strips comments, *except* inside
  `<nowiki>`/`<pre>`/`<syntaxhighlight>`/`<source>` where they are literal text. Verified:
  comment after `{|`, after `|-`, inside a cell, in a caption, and on its own line all
  convert.

- **Known residual, not yet fixed:** anything *else* inside a template stays literal.
  `{{nowrap|<math>2 \times 2</math>-[[Matrix (Mathematik)|Matrizen]].}}` delivers the
  formula as math but leaves `[[Matrix (Mathematik)|Matrizen]]` as raw wikitext, because
  pandoc emits the whole template as one raw span. Fixing that means resolving wikilinks
  and templates ourselves before pandoc — a separate piece of work.
- **Coordinates/infobox: not from the dump** — they come from Wikidata `P625` etc. (#D).
- **Distribution = Git LFS for our own iteration**; public distribution is a separate
  question (Releases vs Hugging Face vs LFS quota). Not artifacts: GitHub Free has only
  500 MB of plan artifact storage.
- **The current build artifact sizes already work for download** — treat artifacts as a
  transient handoff, never the release store.

## Phases

### Phase 1 — stabilise what exists (no new architecture)

1. Re-run `de` on current `main` and confirm the merge (`docs == articles`) and the
   solid-segment read path pass at full scale. This is the unverified tail of the
   solid-compression + global-popularity work already committed.
   - **Exit:** merged `de` verifies; a sample of marked-up articles reads correctly
     through `_corpus_md`.

2. Record the real compression ratio on the full build (we have 2.70x on 3k articles;
   the full number replaces the projection).
   - **Exit:** `FUTURE.md` #3 updated with the measured full-corpus number.

### Phase 2 — pandoc pipeline (the dump conversion, scoped)

### Done (on `test/math-passthrough`, 53 commits ahead of `main` — not yet merged, not yet wired into the build)

- `wikitext.convert(wikitext, passthrough_math="on_loss")` — refs/comments stripped,
  unclosed tables repaired, `<math>` lifted verbatim and restored as `$…$`, KaTeX render
  gate. **123 tests green; 0 body-text formula loss across 30 real math articles
  (8,026 `<math>` tags).**
- Real-article fixtures, `katex_check.mjs`/`katex_compare.mjs`, `pandoc` in CI.
- Two pandoc findings: (1) an HTML comment in a `{|` opener abandons the whole article
  ([jgm/pandoc#12189]); (2) templates are emitted as raw `{=mediawiki}` spans — left as-is
  by deliberate decision (see "template residual" below).

### Template residual (decided, do not re-open without a real parser)

Templates are left to pandoc. Content nested in them stays raw (`{{nowrap|…}}`).
Four separate attempts to reduce this (fenced-block stripping, pre-pandoc unwrap,
delegate-and-re-run) all regressed formula loss from the 0 baseline to +36/+227.
The math contract is already met; template rendering is cosmetic. Revisiting it requires
`mwparserfromhell`, which the project has chosen not to add.

### Remaining (this is the actual gap)

3. **Streaming dump reader** — `pages-articles.xml.bz2` → per-article
   (`page_id`, title, wikitext), feeding `convert()`. No such reader exists yet.
   - **File:** `slobindex/build/dump_reader.py` (stdlib `bz2` + `xml.etree`, page-at-a-time).
   - **Exit:** one chunk's articles convert end-to-end; fixtures already green.

4. **Wire `wikitext` into the build** — replace `build_corpus.py`'s `.slob`/`markup.py`
   input with the dump reader + `convert()`. The plan/chunk/assemble topology (Phases 3–6)
   stays; only the conversion source changes.
   - **Exit:** a `de` 3k-article chunk builds from the dump (not `.slob`) with the same
     schema; `docs == articles`; spot-reads show `$…$` math, pipe tables, no `<math>` leak.

### Phase 3 — the chunk-assignment build (your 4-step plan)

6. **`plan` job** produces the global `chunk_assign.tsv` (chunk_id, key, page_id, rank)
   from pageviews, ordered, cut into ~200 MB chunks. This is the single source of truth;
   it also fixes the per-volume-locality bug (popularity must be global).
   - **Exit:** an offline test asserts shard/chunk boundaries are contiguous in rank.

7. **`build` job** (one per chunk, parallel): reads its chunk's articles, converts
   (pandoc), solid-compresses into `chunk-<id>.db`, uploads for handoff.
   - **Exit:** N parallel chunk files re-assemble exactly; chunk size ≈ 200 MB.

8. **`assemble` job** concatenates in rank order, drops `fts_stage`, writes the manifest.
   - **Exit:** `docs == articles`, order follows popularity, one corpus-file per lang.

### Phase 4 — distribution

9. Wire Git LFS for `*.db` in the repo; a `publish` job pushes the assembled corpus.
   - **Exit:** a fresh `git lfs pull` reproduces the corpus; sha256 matches the manifest.

### Phase 5 — Wikidata and infobox (dependent on #3's `page_id`)

10. `page_props` -> QID join; `wikidata.db` from `latest-truthy` with the six filters in
    #6; generic infobox renderer. Backfill coordinates from `P625` (the thing pandoc
    drops and Wikidata owns).
    - **Exit:** the coords we deliberately lost in Phase 2 are restored from Wikidata.

### Phase 6 — dated chunk versions (partial updates)

11. Immutable `v1-poprank-<date>` chunks, newest-first attach with fallback,
    `status`/`versions`/safe-to-delete (library-wide `page_id` containment).
    - **Exit:** updating only the popular chunks loses no article; the `versions`
      listing correctly reports "safe to delete".

### Backlog (anytime)
- vectors in CI; vector hash cache; inbound-link popularity fallback.

## Sequence and dependencies

```
1 ─ 2 ──> 3 ─ 4 ─> 5 ─ 6 ─ 7 ─ 8 ──> 9 ──> 10 ─> 11
      (stabilise)   (pandoc)      (chunk build)  (dist)   (wikidata) (versioned chunks)
```

Phases 6–11 need `page_id`, which arrives in Phase 3 (the dump reader). Phases 1–2 are
independent and deliver value immediately; Phase 3 is the step that unblocks the rest.

## Cost (rough)

| phase | effort (impl + test) |
|---|---|
| 1 | 0.5 d |
| 2 | 2–3 d |
| 3 | 3–4 d |
| 4 | 0.5 d |
| 5 | 4–5 d |
| 6 | 3–4 d |

Total ~15–20 d; the critical path is 1→2→3→5→6, with 4 parallelisable against 3.
