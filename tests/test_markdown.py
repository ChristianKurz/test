"""HTML -> markdown conversion: the rules that were each a bug once."""

from __future__ import annotations

import pytest

from slobindex.build.build_markdown import _fix_definition_colons, html_to_markdown

MATH_SPAN = (
    '<span class="mwe-math-element mwe-math-element-inline" data-tex="{tex}">'
    '<img class="mwe-math-fallback-image-inline"></span>'
)


def math(tex):
    return MATH_SPAN.format(tex=tex)


def test_math_recovered_from_data_tex():
    md = html_to_markdown("<p>Es gilt " + math("a^2 + b^2 = c^2") + " hier.</p>")
    assert "$a^2 + b^2 = c^2$" in md


def test_math_without_data_tex_is_dropped_not_leaked():
    md = html_to_markdown('<p>Text <span class="mwe-math-element"></span> Ende</p>')
    assert "<span" not in md
    assert "Text" in md and "Ende" in md


def test_a2_header_toc_is_removed():
    html = '<details id="a2-article-header"><a href="#x">Inhalt</a></details><p>Der Artikel.</p>'
    md = html_to_markdown(html)
    assert "Inhalt" not in md
    assert "Der Artikel." in md


def test_template_maintenance_noise_is_removed():
    md = html_to_markdown("<p>Vorlage:Infobox Gemeinde/Wartung/Vorwahl enthält Text</p><p>Satz.</p>")
    assert "Vorlage:" not in md


def test_heading_and_list_and_table_survive():
    html = "<h2>Titel</h2><ul><li>eins</li><li>zwei</li></ul><table><tr><th>A</th></tr><tr><td>1</td></tr></table>"
    md = html_to_markdown(html)
    assert "## Titel" in md
    assert "- eins" in md
    assert "| A |" in md


@pytest.mark.parametrize(
    ("src", "expected"),
    [
        (": $x = a$", "$$x = a$$"),
        (": $x = a$.", "$$x = a$$"),          # trailing punctuation is not part of the formula
        (": plain text", "* plain text"),
        ("normal", "normal"),
    ],
)
def test_definition_colons_are_rewritten(src, expected):
    out = _fix_definition_colons(src)
    assert expected in out
    assert not out.startswith(": ")


def test_display_math_gets_its_own_paragraph():
    """KaTeX only treats $$…$$ as display when it is not merged into one paragraph."""
    out = _fix_definition_colons(":\u0020$a$\n: $b$")
    assert "$$a$$\n\n$$b$$" in out


def test_unknown_tags_do_not_leak_into_text():
    """The dumps contain pseudo-tags; the parser must drop them, not emit them raw.

    (A rule that tried to *keep* the text instead was removed: 400 articles of the
    real dump contain no such tag, so it was dead code.)
    """
    md = html_to_markdown("<p>Der <Regierungsbezirk> Tübingen</p>")
    assert "<Regierungsbezirk>" not in md
    assert "Tübingen" in md
