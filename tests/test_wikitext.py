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
