"""The unified schema must stay the single source of truth.

The bug this guards against: a column was removed from the corpus (the plain-text
column), but three insert call sites in other files still supplied it, so the arity
silently disagreed and rows were dropped.
"""

from __future__ import annotations

import sqlite3

from slobindex import schema


def test_articles_column_count_is_stable():
    assert schema.ARTICLES_COLS == [
        "key", "slug", "lang", "vol", "bin", "item",
        "seg", "off", "len", "html_bytes", "md_bytes", "pop",
    ]
    assert len(schema.ARTICLES_COLS) == 12


def test_docs_columns_are_stable():
    assert schema.DOCS_COLS == ["id", "key", "norm", "vol", "bin", "item", "lat", "lon", "slug"]


def test_schema_creates_the_expected_tables():
    con = sqlite3.connect(":memory:")
    con.executescript(schema.SCHEMA)
    names = {r[0] for r in con.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    for t in schema.TABLES:
        assert t in names, t
    # fts is the virtual table + its shadow tables
    assert "articles" in names and "fts" in names and "docs" in names


def test_placeholders_match_the_column_count():
    n = len(schema.ARTICLES_COLS)
    assert schema.placeholders(schema.ARTICLES_COLS).count("?") == n


def test_insert_arity_agrees_with_the_schema():
    """INSERT OR REPLACE INTO articles VALUES(<9 ?>) must match ARTICLES_COLS arity."""
    con = sqlite3.connect(":memory:")
    con.executescript(schema.SCHEMA)
    ph = schema.placeholders(schema.ARTICLES_COLS)
    row = ("K", "K_slug", "de", "v", 0, 1, 0, 0, 2, 100, 50, 7)  # 12 values
    con.execute("INSERT OR REPLACE INTO articles VALUES%s" % ph, row)
    assert con.execute("SELECT count(*) FROM articles").fetchone()[0] == 1
