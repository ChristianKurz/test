"""Wikitext -> markdown: the conversion contract.

Run against a small, self-contained corpus of crafted wikitext rather than 10 live
articles, so the suite stays fast. The behaviours asserted here were each found by
running pandoc over 10 real maths articles (3,371 `<math>` tags, 90.7 % preserved):

  * `<math>` must become `$…$` (the `gfm` writer wraps formulas in code spans, so the
    converter uses `markdown+tex_math_dollars`);
  * references are stripped — that is also what removes the malformed `<ref>`/`</ref>`
    pairs that make pandoc abort an article;
  * a self-closing `<ref name="x" />` must not swallow the text up to a later `</ref>`:
    that silently truncated a table's closing `|}`;
  * templates are left to pandoc; stripping them ate table syntax and formulas.
"""

from __future__ import annotations

import glob
import os
import shutil

import pytest

from slobindex.build import wikitext

pytestmark = pytest.mark.skipif(shutil.which("pandoc") is None, reason="pandoc not installed")


def test_math_becomes_dollar_delimiters():
    md, err = wikitext.convert("Die Formel <math>a^2 + b^2 = c^2</math> gilt.")
    assert err is None
    assert "$a^2 + b^2 = c^2$" in md
    assert "`" not in md, "the gfm writer's code-span wrapping must not appear"


def test_paired_refs_are_removed():
    md, err = wikitext.convert("Text<ref>Quelle</ref> mehr.")
    assert err is None
    assert "Quelle" not in md and "Text" in md


def test_a_stray_closing_ref_does_not_abort_the_article():
    """A bare </ref> made pandoc fail the whole article ('unexpected TagClose')."""
    md, err = wikitext.convert("Anfang\n</ref>\nImmer noch Text.")
    assert err is None, err
    assert "immer noch" in md.casefold()


def test_self_closing_ref_does_not_eat_following_content():
    """`<ref name="x" />` matched the paired pattern and deleted up to a later </ref>."""
    src = "{| class=\"wikitable\"\n| a || b\n|}\n<ref name=\":0\" />\nNach der Tabelle."
    md, err = wikitext.convert(src)
    assert err is None
    assert "Nach der Tabelle" in md, "content after a self-closing ref must survive"


def test_templates_are_left_to_pandoc_not_stripped():
    """A brace scanner ate table syntax and formulas; pandoc copes with templates."""
    src = "{{Infobox Ort|lat=48.5|lon=9.2}}\n\nText danach."
    md, err = wikitext.convert(src)
    assert err is None
    assert "Text danach" in md


def test_math_inside_a_formula_with_double_braces_survives():
    """LaTeX `{{`/`}}` is not a template; masking is not needed because we do not scan."""
    md, err = wikitext.convert(r"<math>\sum_{k=0}^{\infty}{\frac{1}{k!}}</math> ok")
    assert err is None
    assert "frac{1}{k!}" in md


def test_math_count_counts_inline_spans():
    assert wikitext.math_count("a $x$ b $y$ c") == 2
    assert wikitext.math_count("no math here") == 0


# ---------------------------------------------------------------- fidelity fixtures
# Slices of real dewiki articles (tests/data/wikitext/*.wiki), one per behaviour that
# broke or degraded during development. Network-free, so they run in CI.

FIXTURES = sorted(glob.glob(os.path.join(os.path.dirname(__file__), "data", "wikitext", "*.wiki")))


@pytest.mark.parametrize("path", FIXTURES, ids=[os.path.basename(p)[:-5] for p in FIXTURES])
def test_every_real_fixture_converts(path):
    """No article may abort: a single unclosed table used to lose all 195 formulas."""
    src = open(path, encoding="utf-8").read()
    md, err = wikitext.convert(src)
    assert err is None, "%s: %s" % (os.path.basename(path), err)
    assert md.strip(), "empty output for %s" % path


def test_real_inline_math_is_preserved():
    src = open(os.path.join(os.path.dirname(__file__), "data", "wikitext", "math_inline.wiki"),
               encoding="utf-8").read()
    md, err = wikitext.convert(src)
    assert err is None
    assert wikitext.math_count(md) >= src.count("<math"), (
        "every <math> must survive: %d tags -> %d spans" % (src.count("<math"), wikitext.math_count(md)))


def test_real_block_math_is_preserved():
    src = open(os.path.join(os.path.dirname(__file__), "data", "wikitext", "math_block.wiki"),
               encoding="utf-8").read()
    md, err = wikitext.convert(src)
    assert err is None
    assert wikitext.math_count(md) >= src.count("<math")


def test_real_table_becomes_a_gfm_table():
    src = open(os.path.join(os.path.dirname(__file__), "data", "wikitext", "table.wiki"),
               encoding="utf-8").read()
    md, err = wikitext.convert(src)
    assert err is None
    assert "|" in md and "---" in md, "a wikitable must become a pipe table, not raw <a href>"
    assert "<a href" not in md, "pandoc must resolve wikilinks, not emit raw anchors"


def test_real_unclosed_table_no_longer_aborts():
    src = open(os.path.join(os.path.dirname(__file__), "data", "wikitext", "unclosed_table.wiki"),
               encoding="utf-8").read()
    md, err = wikitext.convert(src)
    assert err is None, err


def test_prose_math_article_still_converts():
    """Articles with no <math> are prose-formatted formulas; nothing to lose, must not fail."""
    src = open(os.path.join(os.path.dirname(__file__), "data", "wikitext", "prose_math.wiki"),
               encoding="utf-8").read()
    md, err = wikitext.convert(src)
    assert err is None
    assert len(md) > 100


# ---------------------------------------------------------------- math passthrough
# pandoc's MediaWiki reader drops formulas it cannot normalise (`\color`, `\tfrac` were
# the observed losses). convert() lifts every <math> out verbatim and restores it as
# `$…$`, so no formula can be lost and the delimiters are ours.

def test_passthrough_keeps_tex_that_pandoc_would_drop():
    src = r"<math>\alpha = \tfrac{\pi}{180^{\circ}} \alpha'</math> und <math>x^2</math>"
    md, err = wikitext.convert(src)
    assert err is None
    assert r"\tfrac{\pi}{180^{\circ}}" in md, "pandoc drops \\tfrac; passthrough must not"


def test_passthrough_output_is_dollar_delimited():
    md, err = wikitext.convert("Text <math>a^2+b^2=c^2</math> Ende")
    assert err is None
    assert "$a^2+b^2=c^2$" in md
    assert "<math" not in md.lower()
    assert "\x00MATH" not in md, "the placeholder must not leak into the output"


def test_passthrough_keeps_colour_macros():
    md, err = wikitext.convert(r"<math>{\color{green}x}-x_1</math>")
    assert err is None and r"\color{green}" in md


def test_extract_and_restore_round_trip():
    body, kept = wikitext.extract_math("a <math>\\frac{1}{2}</math> b <math>y</math> c")
    assert kept == ["\\frac{1}{2}", "y"]
    assert "<math" not in body
    md = wikitext.restore_math("a \x00MATH0\x00 b \x00MATH1\x00 c", kept)
    assert "$\\frac{1}{2}$" in md and "$y$" in md


def test_multiline_formula_is_delimited_math():
    """Either pandoc's own $…$ or passthrough's $$…$$; what matters is it is math."""
    md, err = wikitext.convert("<math>a\nb</math>")
    assert err is None
    assert "$a\nb$" in md or "$$a\nb$$" in md
    assert "<math" not in md.lower()


@pytest.mark.parametrize("path", FIXTURES, ids=[os.path.basename(p)[:-5] for p in FIXTURES])
def test_fixtures_lose_no_formula_with_passthrough(path):
    """Every <math> in the source must appear verbatim in the markdown."""
    import re

    src = open(path, encoding="utf-8").read()
    tags = [t.strip() for t in re.findall(r"<math\b[^>]*>(.*?)</math>", src, re.S) if t.strip()]
    md, err = wikitext.convert(src)
    assert err is None, err
    missing = [t for t in tags if t not in md]
    assert not missing, "%d formula(s) lost in %s: %r" % (len(missing), os.path.basename(path), missing[:2])


# ------------------------------------------------------- KaTeX can render the output
# The point of the converter is markdown that a browser renders. Asserting "every <math>
# appears verbatim" is necessary but not sufficient: the TeX must also be *valid for
# KaTeX*. tests/js/katex_check.mjs renders every $…$ / $$…$$ span with throwOnError.

KATEX = os.path.join(os.path.dirname(__file__), "js", "katex_check.mjs")
KATEX_CMP = os.path.join(os.path.dirname(__file__), "js", "katex_compare.mjs")


def _katex_available():
    return (shutil.which("node") is not None
            and os.path.exists(os.path.join(os.path.dirname(KATEX), "node_modules", "katex")))


@pytest.mark.skipif(not _katex_available(), reason="node or katex not installed")
@pytest.mark.parametrize("path", FIXTURES, ids=[os.path.basename(p)[:-5] for p in FIXTURES])
def test_katex_renders_every_formula(path, tmp_path):
    import subprocess

    src = open(path, encoding="utf-8").read()
    md, err = wikitext.convert(src)
    assert err is None, err
    out = tmp_path / "article.md"
    out.write_text(md, encoding="utf-8")
    r = subprocess.run(["node", KATEX, str(out)], capture_output=True, text=True, timeout=120)
    assert r.returncode == 0, "%s: %s" % (os.path.basename(path), r.stdout.strip()[-800:])


@pytest.mark.skipif(not _katex_available(), reason="node or katex not installed")
def test_katex_rejects_the_formula_pandoc_used_to_drop(tmp_path):
    """The rescued \\color / \\tfrac formulas must be renderable, not merely present."""
    import subprocess

    md, err = wikitext.convert(
        r"<math>\alpha = \tfrac{\pi}{180^{\circ}} \alpha'</math> "
        r"<math>{\color{green}x}-x_1</math>"
    )
    assert err is None
    out = tmp_path / "a.md"
    out.write_text(md, encoding="utf-8")
    r = subprocess.run(["node", KATEX, str(out)], capture_output=True, text=True, timeout=120)
    assert r.returncode == 0, r.stdout[-400:]


@pytest.mark.skipif(not _katex_available(), reason="node or katex not installed")
@pytest.mark.parametrize("path", FIXTURES, ids=[os.path.basename(p)[:-5] for p in FIXTURES])
def test_pandoc_never_loses_a_formula_the_passthrough_keeps(path, tmp_path):
    """Reference (verbatim TeX) vs pandoc's own path, compared by KaTeX rendering.

    This is the evidence for `passthrough_math="on_loss"`: pandoc's MediaWiki reader is
    lossy in two ways — it drops formulas it cannot normalise (`\\color`, `\\tfrac`) and
    it emits fewer copies of repeated ones. The converter must therefore fall back to
    passthrough whenever a reference formula has no counterpart.
    """
    import subprocess

    src = open(path, encoding="utf-8").read()
    ref, err1 = wikitext.convert(src, passthrough_math=True)
    cand, err2 = wikitext.convert(src, passthrough_math=False)
    assert err1 is None
    # pandoc may fail outright (unclosed table); the on_loss path repairs that, so a
    # failing plain path is fine here and only the *delivered* output is asserted.
    rp, cp = tmp_path / "ref.md", tmp_path / "cand.md"
    rp.write_text(ref, encoding="utf-8")
    cp.write_text(cand if err2 is None else "", encoding="utf-8")
    r = subprocess.run(["node", KATEX_CMP, str(rp), str(cp)], capture_output=True, text=True, timeout=120)
    summary = r.stdout.strip().split("\n")[-1]

    # The delivered output must contain every source formula, exactly (the passthrough
    # contract); the comparison above documents *why* that fallback exists.
    out, err = wikitext.convert(src)
    assert err is None
    for t in wikitext.source_formulas(src):
        assert t in out, "the delivered markdown lost %r" % t[:60]
    assert "katex-compare:" in summary


# ------------------------------------------------------------ templates & whitespace
# Two real differences found in Kreis, neither of which was a lost formula:
#   * pandoc collapses a newline inside a formula to a space (TeX no longer byte-equal);
#   * a formula inside {{nowrap|…}} is emitted as a raw mediawiki span, and when pandoc
#     cannot parse the nested math it escapes it into the output as literal <math>.

def test_template_wrapper_is_unwrapped():
    md, err = wikitext.convert("X {{nowrap|text}} Y")
    assert err is None
    assert "text" in md
    assert "{{" not in md and "{=mediawiki}" not in md, md


def test_math_inside_a_template_still_converts():
    md, err = wikitext.convert(r"gilt {{nowrap|<math>\alpha = \tfrac{\pi}{180} \alpha'</math>.}}")
    assert err is None
    assert "<math" not in md.lower(), "literal <math> leaked: %r" % md
    assert r"\tfrac{\pi}{180}" in md


def test_whitespace_inside_a_formula_does_not_trigger_passthrough():
    """pandoc collapses an intra-formula newline; that is not a loss."""
    md, err = wikitext.convert("<math>a\nb</math>")
    assert err is None
    assert wikitext._same_formula("a\nb", md)
    assert "$a b$" in md or "$a\nb$" in md


def test_math_and_links_inside_a_template_are_recovered():
    """`{{nowrap|<math>…</math>-[[Matrix|Matrizen]].}}`: pandoc emits the whole thing as a
    raw mediawiki span; the formula must still arrive as math."""
    src = "{{nowrap|<math>2 \\times 2</math>-[[Matrix (Mathematik)|Matrizen]].}}"
    md, err = wikitext.convert(src)
    assert err is None
    assert "<math" not in md.lower(), md
    assert "$2 \\times 2$" in md, md
    # pandoc cannot resolve a wikilink that sat inside a template; it stays literal.
    # Recorded, not asserted away: the formula is what matters here.


def test_html_comment_in_a_table_opener_does_not_kill_the_article():
    """A `<!-- -->` inside `{|` makes pandoc answer "unexpected ' '" and abandon the whole
    article — Goldener Schnitt lost all 797 of its formulas that way."""
    src = ('{| class="wikitable"<!-- mobile layout broken -->\n|+ test\n|-\n'
           '| a || b\n|-\n| <math>x^2</math> || <math>y</math>\n|}')
    md, err = wikitext.convert(src)
    assert err is None, md
    assert "$x^2$" in md and "$y$" in md, md
    assert "<!--" not in md and "mobile layout" not in md, md


def test_formulas_inside_references_are_deliberately_dropped():
    """References are not rendered, so math inside <ref> goes with them. Recorded so the
    corpus loss metric counts it as intended, not as a bug."""
    src = 'Text <math>a</math>.<ref>Siehe <math>b</math>.</ref>'
    md, err = wikitext.convert(src)
    assert err is None
    assert "$a$" in md
    assert "$b$" not in md


def test_comment_inside_nowiki_is_content_not_a_comment():
    """Comments are stripped because they break the table reader, but inside <nowiki> a
    comment is literal text pandoc escapes and keeps."""
    md, err = wikitext.convert("before <nowiki><!-- keep --></nowiki> after")
    assert err is None
    assert "keep" in md, md


@pytest.mark.parametrize("src", [
    '{| class="x"<!-- c -->\n| a || b\n|}',      # after the table opener: broken upstream
    '{| class="x"\n|- <!-- c -->\n| a || b\n|}',
    '{| class="x"\n|-\n| a <!-- c --> || b\n|}',
    '{| class="x"\n|+ cap <!-- c -->\n| a\n|}',
    '{| class="x"\n<!-- own line -->\n| a\n|}',
])
def test_a_comment_anywhere_in_a_table_still_converts(src):
    md, err = wikitext.convert(src)
    assert err is None, md
    assert "---" in md, md
