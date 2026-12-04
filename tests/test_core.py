"""Search and lookup against the tiny fixture index."""

from __future__ import annotations

from slobindex import core
from slobindex.hints import DAB_SUFFIX


def test_available_langs_sees_the_fixture(data_root):
    assert core.available_langs() == ["de"]


def test_available_langs_tolerates_missing_dir(monkeypatch, tmp_path):
    monkeypatch.setattr(core, "INDEX_DIR", str(tmp_path / "nope"))
    monkeypatch.setattr(core, "DIRS", [str(tmp_path / "nope")])
    assert core.available_langs() == []


def test_exact_title_ranks_first(data_root):
    hits = core.search("Bauhaus", "de", 3)
    assert hits[0]["title"] == "Bauhaus"
    assert "title-exact" in hits[0]["why"]


def test_multiword_query_surfaces_both_nouns(data_root):
    """Was a real bug: 'Katze Tiger' returned only substrings (Tigerung)."""
    titles = [h["title"] for h in core.search("Katze Tiger", "de", 5)]
    assert "Katze" in titles
    assert any(t.casefold() == "tiger" for t in titles)


def test_unknown_language_returns_nothing_not_another_language(data_root):
    assert core.search("Bauhaus", "fr", 3) == []


def test_snippet_comes_from_the_shadow_table(data_root):
    hits = core.search("Bauhaus", "de", 1)
    assert hits and hits[0]["snippet"]
    assert "Kunstschule" in hits[0]["snippet"]


def test_urls_carry_the_language(data_root):
    hits = core.search("Katze", "de", 1)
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
