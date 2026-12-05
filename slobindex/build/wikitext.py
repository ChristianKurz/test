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


# Each <math>…</math> is lifted out verbatim before pandoc sees it and put back as
# `$tex$` afterwards. pandoc's MediaWiki reader drops what it cannot normalise
# (\color, \tfrac were the observed losses), so the only way to guarantee both that no
# formula is lost *and* that the output is `$…$` is to own both ends of the conversion.
_MATH = re.compile(r"<math\b[^>]*>(.*?)</math\s*>", re.S | re.I)
_PLACEHOLDER = "\x00MATH%d\x00"


def extract_math(wikitext):
    """Pull formulas out verbatim. Returns (text with placeholders, [tex, ...])."""
    kept = []

    def take(m):
        tex = m.group(1).strip()
        if not tex:
            return ""
        kept.append(tex)
        return _PLACEHOLDER % (len(kept) - 1)

    return _MATH.sub(take, wikitext), kept


def restore_math(markdown, kept):
    """Put the exact TeX back as `$…$` (display formulas keep their own line)."""
    for n, tex in enumerate(kept):
        ph = _PLACEHOLDER % n
        if ph in markdown:
            markdown = markdown.replace(ph, ("$$%s$$" if "\n" in tex else "$%s$") % tex)
    return markdown


def _pandoc(body, timeout):
    """Run pandoc once. Returns (markdown, error)."""
    try:
        p = subprocess.run(
            ["pandoc", "-f", "mediawiki", "-t", "markdown+tex_math_dollars"],
            input=body, capture_output=True, text=True, timeout=timeout,
        )
    except (OSError, subprocess.SubprocessError) as e:
        return "", str(e)
    if p.returncode != 0:
        return "", (p.stderr or "pandoc failed").strip().split("\n")[0]
    return p.stdout, None


def source_formulas(wikitext):
    """The `<math>` bodies of an article, stripped, empty ones dropped."""
    return [m.group(1).strip() for m in _MATH.finditer(wikitext) if m.group(1).strip()]


def convert(wikitext, passthrough_math="on_loss", timeout=60):
    """Wikitext -> markdown. Returns (markdown, error) — error is None on success.

    `passthrough_math`:
      "on_loss" (default) — pandoc first; re-convert with verbatim passthrough only when
                            pandoc dropped a formula or failed. Pandoc keeps ownership
                            of the normal case, and this heals itself if upstream fixes
                            the MediaWiki reader.
      True                — always passthrough (byte-exact TeX; used by fixtures/tests)
      False               — never passthrough (the plain pandoc path)
    """
    body = clean(wikitext)
    wanted = source_formulas(body)

    def passthrough():
        lifted, kept = extract_math(body)
        md, err = _pandoc(lifted, timeout)
        return (md, err) if err else (restore_math(md, kept), None)

    if passthrough_math is True:
        return passthrough()
    md, err = _pandoc(body, timeout)
    if passthrough_math is False:
        return md, err
    # "on_loss": a pandoc failure, or any formula missing from its output, falls back
    if err or any(t not in md for t in wanted):
        return passthrough()
    return md, None


def math_count(markdown):
    """Number of `$…$` spans — the check that formulas survived.

    Deliberately simple: count dollar signs and halve. An earlier version required
    1-400 non-newline characters between delimiters and undercounted by 20 % on article
    with long or multi-line formulas (329 reported against 411 formulas actually present).
    """
    return markdown.count("$") // 2
