"""Tests that need a real .slob and therefore run only with `-m slow`.

    pytest -m slow          # needs /sdcard/wikipedia (or $SLOB_DIR)
    pytest                  # skips these

What they cover that fixtures cannot: aard2's actual markup (data-tex formulas, the
a2 header, definition lists) and the real converter's output quality.
"""

from __future__ import annotations

import os

import pytest

from slobindex import slobread
from slobindex.build import build_markdown as bm

SLOB_DIR = os.environ.get("SLOB_DIR", "/sdcard/wikipedia")

pytestmark = pytest.mark.slow


def _slobs(lang="de"):
    if not os.path.isdir(SLOB_DIR):
        pytest.skip("no slob directory: %s" % SLOB_DIR)
    found = [
        os.path.join(SLOB_DIR, n)
        for n in sorted(os.listdir(SLOB_DIR))
        if n.startswith(lang + "wiki") and n.endswith(".slob")
    ]
    if not found:
        pytest.skip("no %s slob in %s" % (lang, SLOB_DIR))
    return found


@pytest.fixture(scope="module")
def article():
    """A math-heavy article, looked up across all volumes (it lives in vol-02)."""
    for path in _slobs():
        slob = slobread.Slob(path)
        for key, b, i, frag in slob.iter_refs():
            if frag or key != "Kreis (Geometrie)":
                continue
            return key, slob.get(b, i)[1]
    pytest.skip("Kreis (Geometrie) not found in any volume")


def test_real_markup_yields_math_and_headings(article):
    _key, markup = article
    md = bm.html_to_markdown(markup)
    # Kreis (Geometrie) carries 400+ formulas; Bauhaus has none, so the fixture
    # deliberately picks an article with math.
    assert md.count("$") > 100, "data-tex formulas must become markdown math"
    assert "\n## " in md, "section headings must survive"
    assert "a2-article-header" not in md


def test_real_markup_has_no_stray_definition_colons(article):
    _key, markup = article
    md = bm.html_to_markdown(markup)
    assert not [ln for ln in md.split("\n") if ln.startswith(": ")]


def test_refs_title_wins_over_the_redirecting_header(article):
    """The header follows redirects: it says "Kreis" where the article is
    "Kreis (Geometrie)". Using the header as the key mislabels the article, so the
    refs table must win."""
    key, markup = article
    assert bm.markup_key(markup) != key, "this fixture exists because they differ"
    assert key == "Kreis (Geometrie)"


def test_converted_article_is_substantially_smaller(article):
    _key, markup = article
    md = bm.html_to_markdown(markup)
    assert len(md) < 0.75 * len(markup), "markdown should be well under the markup size"
