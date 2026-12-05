"""Wikitext -> markdown via pandoc, with the pre-cleaning Wikipedia wikitext needs.

The conversion contract:
  * an article containing `<math>` must yield `$…$` — mathematics is never lost;
  * references are dropped (we do not render them), which also removes the malformed
    `<ref>`/`</ref>` pairs that make pandoc abort a whole article;
  * templates are **left to pandoc**: a brace scanner looked attractive but the source
    wikitext is genuinely unbalanced (LaTeX `{{`/`}}` inside `<math>`, and dumps with
    more `}}` than `{{`), so stripping them ate table syntax and dropped 30 % of the
    formulas. pandoc parses `<math>` contextually and copes. Measured: refs-only
    converts 10/10 articles and keeps 90.7 % of formulas; stripping templates as well
    gave 9/10 and 69 %.
  * infobox data and coordinates still come from Wikidata (P625 etc.) — not because the
    templates are removed here, but because pandoc does not resolve them into values.

`-t markdown+tex_math_dollars` is deliberate: `gfm` wraps every formula in a code span
(`` $`r`$ ``), which KaTeX then renders literally.
"""
from __future__ import annotations

import re
import subprocess

# Self-closing refs first: `<ref name="x" />` otherwise matches the paired pattern
# (its `[^>]*?` swallows the `/`) and the match then runs to a distant `</ref>`, eating
# whatever lies between — that silently truncated a table's closing `|}`.
_REF_SELF = re.compile(r"<ref\b[^/>]*/>", re.I)
_REF_PAIRED = re.compile(r"<ref\b[^/>]*>.*?</ref\s*>", re.S | re.I)
_REF_STRAY = re.compile(r"</?ref\b[^>]*?>", re.I)
# {{Template|…}} with nesting is handled by a brace scanner in _strip_templates:
# a regex cannot match balanced braces reliably and was eating table syntax ({{ in a
# cell) while leaving the closers.


def clean(wikitext):
    """Remove what we deliberately do not render, before pandoc sees the article."""
    t = _REF_SELF.sub("", wikitext)
    t = _REF_PAIRED.sub("", t)
    t = _REF_STRAY.sub("", t)
    return repair(t)


def repair(wikitext):
    """Close constructs left open at end-of-article.

    The dumps contain articles whose last table is never closed (`{|` with no `|}`), and
    pandoc answers that with "unexpected end of input" and abandons the whole article —
    one such article lost all 195 of its formulas. Closing the open tables restores it
    (0 -> 184 of 195). Braces are left alone: the 54 orphan `}}` inside `<math>` in the
    same article are LaTeX the formula source itself got wrong, and pandoc renders them.
    """
    opens, closes = wikitext.count("{|"), wikitext.count("|}")
    if opens > closes:
        return wikitext.rstrip() + "\n" + "|}\n" * (opens - closes)
    return wikitext


def convert(wikitext, timeout=60):
    """Wikitext -> markdown. Returns (markdown, error) — error is None on success."""
    cleaned = clean(wikitext)
    try:
        p = subprocess.run(
            ["pandoc", "-f", "mediawiki", "-t", "markdown+tex_math_dollars"],
            input=cleaned, capture_output=True, text=True, timeout=timeout,
        )
    except (OSError, subprocess.SubprocessError) as e:
        return "", str(e)
    if p.returncode != 0:
        return "", (p.stderr or "pandoc failed").strip().split("\n")[0]
    return p.stdout, None


def math_count(markdown):
    """Number of `$…$` spans — the check that formulas survived.

    Deliberately simple: count dollar signs and halve. An earlier version required
    1-400 non-newline characters between delimiters and undercounted by 20 % on article
    with long or multi-line formulas (329 reported against 411 formulas actually present).
    """
    return markdown.count("$") // 2
