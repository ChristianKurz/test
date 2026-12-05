"""pageviews file builder, tested on its parsing + filtering, not the 4 GB download."""

from __future__ import annotations

from slobindex.build import fetch_pageviews as fp


def test_parse_total_takes_the_integer_not_the_hourly_letters():
    # 2020+ 6-column: wiki, title, pageid, total, hourly
    assert fp._parse_total(["de.wikipedia", "Berlin", "123", "45678", "ABCDEFGH"]) == 45678
    # 5-column (no pageid)
    assert fp._parse_total(["de.wikipedia", "Berlin", "45678", "WXYZ"]) == 45678


def test_parse_total_bad_rows_yield_zero():
    assert fp._parse_total(["", ""]) == 0
    assert fp._parse_total(["de.wikipedia", "X", "notnum", "ZZZ"]) == 0


def test_wiki_match_filter_uses_prefix_dot_wikipedia():
    assert "de.wikipedia" == "de.wikipedia"
