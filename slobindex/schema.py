"""Single source of truth for the unified corpus schema.

`build_corpus` writes it, `merge_corpus` and `core` read it. The column lists live here
so a schema change touches one file.
"""

from __future__ import annotations

# One row per article; `md` is zstd(markdown) and the only copy of the text.
ARTICLES = "articles(key, slug, lang, vol, bin, item, seg, off, len, html_bytes, md_bytes, pop)"
ARTICLES_COLS = ARTICLES[ARTICLES.index("(") + 1: ARTICLES.rindex(")")].replace(" ", "").split(",")

DOCS = "docs(id, key, norm, vol, bin, item, lat, lon, slug)"
DOCS_COLS = DOCS[DOCS.index("(") + 1: DOCS.rindex(")")].replace(" ", "").split(",")

FTS = "fts(key, vol, bin, item, text)"            # contentless: no stored values
FTS_WITH_ROWID = "fts(key, vol, bin, item, text, rowid)"

# The non-id columns, for SELECT/INSERT when a row's id is assigned separately.
ARTICLES_SEL = "key, slug, lang, vol, bin, item, seg, off, len, html_bytes, md_bytes, pop"
DOCS_SEL = "key, norm, vol, bin, item, lat, lon, slug"


# The tables a merged corpus carries. fts_stage is a build aid (plain text so the merger
# can rebuild a contentless fts, which SQL cannot read from zstd); merge_corpus drops it.
TABLES = ("articles", "refs", "docs", "edges", "aliases", "dict", "meta", "fts_stage", "md_seg")

SCHEMA = """
CREATE TABLE IF NOT EXISTS meta(name TEXT PRIMARY KEY, value TEXT);

CREATE TABLE IF NOT EXISTS articles(
  key  TEXT PRIMARY KEY,
  slug TEXT,
  lang TEXT,
  vol  TEXT NOT NULL,
  bin  INTEGER NOT NULL,
  item INTEGER NOT NULL,
  seg  INTEGER NOT NULL,      -- solid markdown segment holding this article
  off  INTEGER NOT NULL,      -- byte offset of the article's markdown in the segment
  len  INTEGER NOT NULL,      -- byte length of that markdown
  html_bytes INTEGER,
  md_bytes   INTEGER,
  pop        INTEGER          -- pageviews at build time; merge orders by it
);
CREATE INDEX IF NOT EXISTS articles_slug ON articles(slug);
CREATE INDEX IF NOT EXISTS articles_seg ON articles(seg);

-- One zstd stream per segment: thousands of articles compressed together, which is
-- what recovers the cross-article redundancy per-article compression cannot see
-- (measured 3.2x on a real dewiki shard). Dict is the language dictionary.
CREATE TABLE IF NOT EXISTS md_seg(seg INTEGER PRIMARY KEY, data BLOB NOT NULL);

CREATE TABLE IF NOT EXISTS refs(
  norm TEXT NOT NULL, key TEXT NOT NULL, vol TEXT NOT NULL,
  bin INTEGER, item INTEGER
);
CREATE INDEX IF NOT EXISTS refs_norm ON refs(norm);

CREATE VIRTUAL TABLE IF NOT EXISTS fts USING fts5(
  key, vol, bin, item, text,
  content='',
  tokenize="unicode61 remove_diacritics 2");

CREATE TABLE IF NOT EXISTS docs(
  id INTEGER PRIMARY KEY, key TEXT, norm TEXT, vol TEXT,
  bin INTEGER, item INTEGER, lat REAL, lon REAL, slug TEXT
);
CREATE UNIQUE INDEX IF NOT EXISTS docs_key ON docs(key);

CREATE TABLE IF NOT EXISTS edges(src INTEGER, dst INTEGER);
CREATE TABLE IF NOT EXISTS aliases(norm TEXT, doc INTEGER, key TEXT);
CREATE TABLE IF NOT EXISTS dict(name TEXT PRIMARY KEY, lang TEXT, data BLOB);

CREATE TABLE IF NOT EXISTS fts_stage(rowid INTEGER PRIMARY KEY, key TEXT, vol TEXT,
  bin INTEGER, item INTEGER, text TEXT);
"""


# An unscoped `INSERT OR REPLACE INTO articles VALUES(...)` needs the arity to match the
# table; compiling the ?-placeholders from ARTICLES_COLS prevents the class of bug where
# a column was added to the schema but not to an insert.
def placeholders(cols):
    return "(" + ",".join("?" * len(cols)) + ")"
