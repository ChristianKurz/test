"""Search and lookup against the tiny fixture index."""

from __future__ import annotations

from slobindex import core
from slobindex.hints import DAB_SUFFIX


def test_available_langs_sees_the_fixture(data_root):
    assert core.available_langs(data_root) == ["de"]


def test_available_langs_tolerates_missing_dir(tmp_path):
    idx = core.Index(data_dir=str(tmp_path / "nope"))
    assert core.available_langs(idx) == []


def test_exact_title_ranks_first(data_root):
    hits = core.search("Bauhaus", "de", 3, index=data_root)
    assert hits[0]["title"] == "Bauhaus"
    assert "title-exact" in hits[0]["why"]


def test_multiword_query_surfaces_both_nouns(data_root):
    """Was a real bug: 'Katze Tiger' returned only substrings (Tigerung)."""
    titles = [h["title"] for h in core.search("Katze Tiger", "de", 5, index=data_root)]
    assert "Katze" in titles
    assert any(t.casefold() == "tiger" for t in titles)


def test_unknown_language_returns_nothing_not_another_language(data_root):
    assert core.search("Bauhaus", "fr", 3, index=data_root) == []


def test_snippet_comes_from_the_shadow_table(data_root):
    hits = core.search("Bauhaus", "de", 1, index=data_root)
    assert hits and hits[0]["snippet"]
    assert "Kunstschule" in hits[0]["snippet"]


def test_urls_carry_the_language(data_root):
    hits = core.search("Katze", "de", 1, index=data_root)
    assert hits[0]["url"].startswith("https://de.wikipedia.org/wiki/")


def test_dab_suffix_matches_the_common_spellings():
    for title in (
        "Kalibrierung (Begriffsklärung)",
        "Foo (disambiguation)",
        "Bar (homonymie)",
    ):
        assert DAB_SUFFIX.search(title), title
    for title in ("Kalibrierung", "Bauhaus", "Tiger"):
        assert not DAB_SUFFIX.search(title), title


def test_two_indexes_are_isolated(data_root, tmp_path):
    """The point of the refactor: two Index instances cannot share cache state.

    The module globals this replaced would have leaked a decompressor or a snippet
    cache from one index into another.
    """
    other = core.Index(data_dir=str(tmp_path / "other"), links_db=str(tmp_path / "other" / "links.db"))
    other.vi = False
    assert data_root is not other
    assert data_root.dctx is not other.dctx
    assert data_root.art_cache is not other.art_cache
    assert data_root.slobs is not other.slobs
    # a query against the fixture populates data_root's caches but not other's
    core.search("Bauhaus", "de", 1, index=data_root)
    # the fixture query may or may not populate art_cache, but two indexes never share
    assert other.art_cache == {}
