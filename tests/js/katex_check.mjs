// Render every $…$ / $$…$$ span in the markdown files given as arguments with KaTeX.
// Exits non-zero if any formula throws, and prints the failures.
import katex from "katex";
import { readFileSync } from "node:fs";

let failed = 0;
let ok = 0;
for (const path of process.argv.slice(2)) {
  const md = readFileSync(path, "utf8");
  // display first, then inline; the same delimiters KaTeX auto-render uses
  const spans = [...md.matchAll(/\$\$([\s\S]+?)\$\$|(?<!\$)\$([^$\n]+?)\$(?!\$)/g)];
  for (const m of spans) {
    const tex = (m[1] ?? m[2]).trim();
    if (!tex) continue;
    try {
      katex.renderToString(tex, { throwOnError: true, displayMode: Boolean(m[1]) });
      ok++;
    } catch (e) {
      failed++;
      console.log(`FAILED ${path}: ${tex.slice(0, 80)} :: ${e.message.split("\n")[0]}`);
    }
  }
}
console.log(`katex: ${ok} ok, ${failed} failed`);
process.exit(failed ? 1 : 0);
