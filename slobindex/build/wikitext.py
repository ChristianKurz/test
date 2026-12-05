"""Wikitext -> markdown via pandoc, with the pre-cleaning Wikipedia wikitext needs.

The conversion contract:
  * an article containing `<math>` must yield `$…$` — mathematics is never lost;
  * references are dropped (we do not render them), which also removes the malformed
    `<ref>`/`</ref>` pairs that make pandoc abort a whole article;
  * a table left unclosed at end-of-article is closed (pandoc answers "unexpected end of
    input" and abandons the whole article otherwise);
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
# An HTML comment inside a table opener breaks pandoc's mediawiki reader outright:
#   {| class="wikitable"<!-- note -->      ->  Error ... unexpected ' '
# it never enters table mode and then reports "unexpected end of input" at EOF, so the
# whole article is abandoned. pandoc fixed only the `|-` variant (upstream f637ccd, issue
# #8110); `tableStart` still has no comment skipping on main.
# Comments carry nothing we render, so they are dropped — but NOT inside <nowiki>/<pre>,
# where they are literal text pandoc would escape and keep.
_HTML_COMMENT = re.compile(r"<!--.*?-->", re.S)
_VERBATIM = re.compile(r"(<(nowiki|pre|syntaxhighlight|source)\b[^>]*>)(.*?)(</\2\s*>)",
                       re.S | re.I)
# {{Template|…}} with nesting is handled by a brace scanner in _strip_templates:
# a regex cannot match balanced braces reliably and was eating table syntax ({{ in a
# cell) while leaving the closers.


def _strip_comments(wikitext):
    """Drop HTML comments, leaving those inside verbatim tags alone."""

    def keep_verbatim(m):
        return m.group(1) + m.group(3).replace("\x00", "<!--") + m.group(4)

    # hide verbatim regions behind markers so the comment regex cannot reach them
    parts = []
    def stash(m):
        parts.append(m.group(0))
        return "\x00V%d\x00" % (len(parts) - 1)

    t = _VERBATIM.sub(stash, wikitext)
    t = _HTML_COMMENT.sub("", t)
    return re.sub(r"\x00V(\d+)\x00", lambda m: parts[int(m.group(1))], t)


def clean(wikitext):
    """Remove what we deliberately do not render, before pandoc sees the article."""
    t = _strip_comments(wikitext)
    t = _REF_SELF.sub("", t)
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
# `$tex$` afterwards. Pandoc's MediaWiki reader and texmath do keep `\color`/`\tfrac`
# (verified: the AST carries them verbatim), so "dropped formulas" was wrong. The real
# differences are two:
#   * whitespace — pandoc collapses a newline inside a formula to a space, so the TeX is
#     no longer byte-identical (harmless, but it breaks exact comparison);
#   * templates — a formula inside `{{nowrap|…}}` is emitted as a raw mediawiki span
#     (`{{nowrap|<math>…</math>}}`{=mediawiki}), so the formula reaches the markdown
#     wrapped in template syntax the viewer cannot render.
# Lifting the math out sidesteps both, and keeps the TeX byte-exact.
_MATH = re.compile(r"<math\b[^>]*>(.*?)</math\s*>", re.S | re.I)
# pandoc leaves templates as inline raw asides: `{{nowrap|…}}`{=mediawiki}. The braces are
# not markdown and not renderable; keep the inner text, drop the wrapper.
_RAW_MEDIAWIKI = re.compile(r"`\{\{[^`]*?\}\}`\{=mediawiki\}")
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


def _strip_raw_templates(markdown):
    """Unwrap pandoc's raw mediawiki template asides.

    `{{nowrap|<math>…</math>}}`{=mediawiki} is not markdown: the braces are literal text
    and the raw-span marker is a pandoc code attribute. Keep the inner template argument
    text (which may carry the formula) and drop the wrapper.
    """

    def unwrap(m):
        inner = m.group(0)[1:-len("`{=mediawiki}")]
        # "{{nowrap|text}}" -> "text"; a bare "{{text}}" -> "text"
        parts = inner[2:-2].split("|", 1)
        return parts[1] if len(parts) == 2 else inner[2:-2]

    return _RAW_MEDIAWIKI.sub(unwrap, markdown)


def source_formulas(wikitext):
    """The `<math>` bodies of an article, stripped, empty ones dropped."""
    return [m.group(1).strip() for m in _MATH.finditer(wikitext) if m.group(1).strip()]


def convert(wikitext, passthrough_math="on_loss", timeout=60):
    """Wikitext -> markdown. Returns (markdown, error) — error is None on success.

    `passthrough_math`:
      "on_loss" (default) — pandoc first, adapted; re-convert with verbatim passthrough
                            only when a formula would not survive. Pandoc keeps
                            ownership of the normal case.
      True                — always passthrough (byte-exact TeX; used by fixtures/tests)
      False               — never passthrough (the plain pandoc path)

    Two adaptations are applied to every result, because they are not fidelity choices:
    template wrappers are unwrapped, and a formula pandoc merged onto one line is
    compared whitespace-insensitively (`_same_formula`).
    """
    body = clean(wikitext)
    wanted = source_formulas(body)

    def passthrough():
        lifted, kept = extract_math(body)
        md, err = _pandoc(lifted, timeout)
        return (md, err) if err else (_strip_raw_templates(restore_math(md, kept)), None)

    if passthrough_math is True:
        return passthrough()
    md, err = _pandoc(body, timeout)
    if err:
        return passthrough() if passthrough_math == "on_loss" else (md, err)
    md = _strip_raw_templates(md)
    if passthrough_math is False:
        return md, None
    # "on_loss": fall back when a formula is absent OR survived as literal <math> text
    # (pandoc fails to parse math nested in a template and escapes it into the output).
    leaked = "<math" in md.lower()
    if leaked or any(not _same_formula(t, md) for t in wanted):
        return passthrough()
    return md, None


def _norm_ws(text):
    return " ".join(text.split())


def _same_formula(tex, markdown):
    """Is `tex` present in `markdown`, allowing whitespace differences?

    pandoc collapses a newline inside a formula to a space, so the TeX is not
    byte-identical even when nothing was lost.
    """
    if tex in markdown:
        return True
    return _norm_ws(tex) in _norm_ws(markdown)


def math_count(markdown):
    """Number of `$…$` spans — the check that formulas survived.

    Deliberately simple: count dollar signs and halve. An earlier version required
    1-400 non-newline characters between delimiters and undercounted by 20 % on article
    with long or multi-line formulas (329 reported against 411 formulas actually present).
    """
    return markdown.count("$") // 2
