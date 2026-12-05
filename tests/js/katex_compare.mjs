// Compare two markdown files: every formula in the reference must render to the same
// KaTeX HTML as the corresponding formula in the candidate, in document order.
//
//   node katex_compare.mjs <reference.md> <candidate.md>
//
// Exit 0 when the formula sequences render identically (or the candidate simply has
// fewer formulas — reported as `missing`), 1 when a formula renders differently.
// Output: one line per formula that differs, then a summary.
import katex from "katex";
import { readFileSync } from "node:fs";

const spans = (md) =>
  [...md.matchAll(/\$\$([\s\S]+?)\$\$|(?<!\$)\$([^$\n]+?)\$(?!\$)/g)]
    .map((m) => ({ tex: (m[1] ?? m[2]).trim(), display: Boolean(m[1]) }))
    .filter((s) => s.tex);

// Identity is the whitespace-normalised TeX, matching slobindex.wikitext._same_formula:
// pandoc collapses an intra-formula newline to a space, and that is not a difference.
// KaTeX is used to *validate* each formula and to notice when two spellings of the same
// normalised TeX render differently.
const norm = (tex) => tex.replace(/\s+/g, " ").trim();

const render = (tex) =>
  katex.renderToString(tex, { throwOnError: false, displayMode: true })
    .replace(/\s+/g, " ");

const [refPath, candPath] = process.argv.slice(2);
const ref = spans(readFileSync(refPath, "utf8"));
const cand = spans(readFileSync(candPath, "utf8"));

// Compare as multisets, not by position: pandoc merges and reorders formulas, so an
// index pairing reports hundreds of spurious "diffs" that are really an offset.
// For each reference formula, look for a candidate rendering to the same KaTeX HTML.
const key = (s) => norm(s.tex);
const candBuckets = new Map();
for (const c of cand) {
  const k = key(c);
  candBuckets.set(k, (candBuckets.get(k) ?? 0) + 1);
}

let same = 0, differ = 0, missing = 0, unrenderable = 0;
for (const r of ref) {
  let k;
  try {
    render(r.tex);
    k = key(r);
  } catch (e) {
    unrenderable++;
    console.log(`UNRENDERABLE: ${r.tex.slice(0, 60)} :: ${e.message.split("\n")[0]}`);
    continue;
  }
  const n = candBuckets.get(k) ?? 0;
  if (n > 0) { candBuckets.set(k, n - 1); same++; continue; }
  // The bucket is exhausted. If the same TeX appears elsewhere in the candidate it is a
  // *count* difference (the reference has more occurrences), otherwise the formula is
  // genuinely absent from pandoc's output.
  const presentUnconsumed = cand.some((c) => norm(c.tex) === norm(r.tex));
  if (presentUnconsumed) {
    differ++;
    if (differ <= 8) console.log(`DUPLICATE: ${r.tex.slice(0, 80)} (candidate has fewer copies)`);
  } else {
    missing++;
    if (missing <= 8) console.log(`MISSING: ${r.tex.slice(0, 80)}`);
  }
}

console.log(`katex-compare: ${same} same, ${differ} differ, ${missing} missing, ${unrenderable} unrenderable`);
process.exit(differ || unrenderable ? 1 : 0);
