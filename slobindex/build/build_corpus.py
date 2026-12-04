"""Build one SQLite file per language: text, search terms, and the link graph.

Why one file: the three older builders each read the whole .slob and each kept its
own copy of the article text --

  build_index   refs + fts(text) + art(snippet)      3.0 GB of text duplicated in fts
  build_links   docs + edges + aliases + lead        240 chars of text per article
  build_markdown md (zstd)                           the text, again

Measured for de: 5.59 + 5.13 + 8.60 GB of derived data over 9.7 GB of slobs, with the
article text stored three times. Reading the slob once and writing one row per article
removes both the duplicate reads and the duplicate text:

  articles(key, slug, lang, vol, bin, item, md BLOB)   zstd(markdown), the only text
  fts      contentless FTS5, terms only                no stored text at all
  refs     title -> (vol, bin, item)                   for lookup
  docs     id, key, norm, vol, bin, item, lat, lon     the link graph's nodes
  edges    src, dst                                    wikilinks
  aliases  norm, doc, key                              redirects / surface forms

Everything that used to read `lead` or `art.snippet` now decompresses the one article
it needs (a few ms), which is cheaper than storing the text a third time.
"""

from __future__ import annotations

import os
import re
import sqlite3
import sys
import time

import zstandard as zstd

from .. import slobread
from . import build_links
from . import build_markdown as bm

SCHEMA = """
CREATE TABLE IF NOT EXISTS meta(name TEXT PRIMARY KEY, value TEXT);

-- one row per article: the only copy of the text
CREATE TABLE IF NOT EXISTS articles(
  key  TEXT PRIMARY KEY,
  slug TEXT,
  lang TEXT,
  vol  TEXT NOT NULL,
  bin  INTEGER NOT NULL,
  item INTEGER NOT NULL,
  md   BLOB NOT NULL,          -- zstd(markdown, dict)
  html_bytes INTEGER,
  md_bytes   INTEGER
);
CREATE INDEX IF NOT EXISTS articles_slug ON articles(slug);

-- lookup by normalised title
CREATE TABLE IF NOT EXISTS refs(
  norm TEXT NOT NULL, key TEXT NOT NULL, vol TEXT NOT NULL,
  bin INTEGER NOT NULL, item INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS refs_norm ON refs(norm);

-- search: terms only, no stored text (content='')
CREATE VIRTUAL TABLE IF NOT EXISTS fts USING fts5(
  key, vol, bin, item, text,
  content='',
  tokenize="unicode61 remove_diacritics 2");

-- link graph
CREATE TABLE IF NOT EXISTS docs(
  id INTEGER PRIMARY KEY, key TEXT, norm TEXT, vol TEXT,
  bin INTEGER, item INTEGER, lat REAL, lon REAL, slug TEXT
);
CREATE UNIQUE INDEX IF NOT EXISTS docs_key ON docs(key);
CREATE INDEX IF NOT EXISTS docs_norm ON docs(norm);
CREATE TABLE IF NOT EXISTS edges(src INTEGER, dst INTEGER);
CREATE TABLE IF NOT EXISTS aliases(norm TEXT, doc INTEGER, key TEXT);

CREATE TABLE IF NOT EXISTS dict(name TEXT PRIMARY KEY, lang TEXT, data BLOB);

-- Plain text of every article, indexed by fts at build time and kept so a merge can
-- re-insert terms: FTS5 with content='' stores no values, and SQL cannot decompress
-- the md blob. `slobindex.build.finish` drops this table after the final merge.
CREATE TABLE IF NOT EXISTS fts_stage(rowid INTEGER PRIMARY KEY, key TEXT, vol TEXT,
  bin INTEGER, item INTEGER, text TEXT);
"""


def _snippet_for_fts(markdown, limit=1500):
    """The text FTS5 indexes. Kept short: terms beyond the lead add nothing."""
    return markdown[:limit]


def build(db_path, slob_paths, lang, jobs=0, limit=None, verbose=True):
    """One pass over every volume: articles, refs, fts and the link graph."""
    con = sqlite3.connect(db_path)
    con.executescript("PRAGMA journal_mode=WAL;PRAGMA synchronous=OFF;" + SCHEMA)
    con.execute("INSERT OR REPLACE INTO meta VALUES(?,?)", ("format", "unified-1"))
    con.commit()

    t0 = time.time()

    # ---- dictionary: trained once per language, from the first volume ----
    dic = _load_dict(con, lang)
    if dic is None:
        samples = []
        first = slobread.Slob(slob_paths[0])
        for _key, b, i, frag in first.iter_refs():
            if frag:
                continue
            try:
                md = bm.html_to_markdown(first.get(b, i)[1])
            except Exception:
                continue
            if md:
                samples.append(md.encode())
            if len(samples) >= bm.DICT_TRAIN_SAMPLE:
                break
        first.close()
        dic = bm.train_dict(samples)
        if dic is not None:
            con.execute("INSERT OR REPLACE INTO dict VALUES(?,?,?)",
                        ("wiki:%s" % lang, lang, dic.as_bytes()))
            con.commit()
        if verbose:
            print("dictionary: %d bytes (%.0fs)"
                  % (len(dic.as_bytes()) if dic else 0, time.time() - t0), flush=True)
    cctx = zstd.ZstdCompressor(level=bm.ZSTD_LEVEL, dict_data=dic) if dic else \
        zstd.ZstdCompressor(level=bm.ZSTD_LEVEL)

    next_id = 1
    for path in slob_paths:
        next_id = _build_volume(con, cctx, path, lang, next_id, limit, verbose)

    con.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    n, hb, mb, zb = con.execute(
        "SELECT count(*), coalesce(sum(html_bytes),0), coalesce(sum(md_bytes),0),"
        " coalesce(sum(length(md)),0) FROM articles").fetchone()
    ne = con.execute("SELECT count(*) FROM edges").fetchone()[0]
    nd = con.execute("SELECT count(*) FROM docs").fetchone()[0]
    con.commit()
    con.close()
    if verbose:
        print("unified %s: %d articles, %d docs, %d edges, %.1f MB html -> %.1f MB zstd"
              % (lang, n, nd, ne, hb / 1e6, zb / 1e6), flush=True)
    return {"articles": n, "docs": nd, "edges": ne, "zst_bytes": zb}


def _load_dict(con, lang):
    row = con.execute("SELECT data FROM dict WHERE lang=? LIMIT 1", (lang,)).fetchone()
    return zstd.ZstdCompressionDict(row[0]) if row else None


def _build_volume(con, cctx, slob_path, lang, next_id, limit, verbose):
    vol = os.path.basename(slob_path).replace(".slob", "")
    if con.execute("SELECT 1 FROM meta WHERE name=?", ("complete:" + vol,)).fetchone():
        if verbose:
            print("already complete:", vol, flush=True)
        return next_id

    slob = slobread.Slob(slob_path)
    # Aard2 keeps historical revisions, so the same title appears in several (bin, item)
    # slots — 12.9 % of vol-03's refs. Keep the first occurrence per title: one article
    # per title, and refs must not carry the duplicates either.
    refs_by_key = {}
    for key, b, i, frag in slob.iter_refs():
        if frag or key.startswith("~/"):
            continue
        refs_by_key.setdefault(key, (b, i))

    t0 = time.time()
    n = 0
    arts, refs, ftses, docs, edgelists = [], [], [], [], []
    skipped = 0
    for key, (b, i) in refs_by_key.items():
        if limit and n >= limit:
            break
        try:
            ctype, markup = slob.get(b, i)
        except Exception:
            continue
        if not markup or "html" not in (ctype or "html"):
            continue
        try:
            md = bm.html_to_markdown(markup)
        except Exception as e:
            skipped += 1
            if skipped <= 5:
                print("  skip %r: %s" % (key, e), file=sys.stderr)
            continue
        if not md:
            continue

        slug = bm.slug_of(bm._bs(markup[:4000]), key)
        loc = build_links.article_location(markup)
        lat, lon = loc if loc else (None, None)
        arts.append((key, slug, lang, vol, b, i, cctx.compress(md.encode()),
                     len(markup.encode()), len(md.encode())))
        refs.append((build_links.fold(key), key, vol, b, i))
        ftses.append((key, vol, b, i, _snippet_for_fts(md)))
        did = next_id + n
        docs.append((did, key, build_links.fold(key), vol, b, i, lat, lon, slug))
        targets = [t for t in build_links.link_targets(markup) if t != key]
        if targets:
            edgelists.append((did, targets))
        # aliases: the page header follows redirects, so it names a surface form
        header = re.sub(r"\s+", " ", bm.markup_key(markup) or key)
        if header != key:
            con.execute("INSERT OR IGNORE INTO aliases VALUES(?,?,?)",
                        (build_links.fold(header), did, header))

        n += 1
        if len(arts) >= 500:
            # edges stay accumulated: their targets may not be written yet
            _flush(con, arts, refs, ftses, docs, [])
            arts, refs, ftses, docs = [], [], [], []
            if verbose and n % 20000 == 0:
                print("  %s: %d articles (%.0fs)" % (vol, n, time.time() - t0), flush=True)
    _flush(con, arts, refs, ftses, docs, [])
    con.executemany("INSERT OR IGNORE INTO edges VALUES(?,?)", _resolve_edges(con, edgelists))
    con.execute("INSERT OR REPLACE INTO meta VALUES(?,?)", ("complete:" + vol, str(n)))
    next_id = next_id + n
    con.commit()
    slob.close()
    if verbose:
        print("volume %s: %d articles (%d skipped) in %.0fs"
              % (vol, n, skipped, time.time() - t0), flush=True)
    return next_id


def _resolve_edges(con, edgelists):
    """(src_id, [target titles]) -> (src_id, dst_id) for targets that exist.

    Doc ids are only known once the articles are written, and a link to an article
    that was skipped must not become an orphan edge, so this runs after the pass.
    """
    out = []
    for src, titles in edgelists:
        rows = con.execute(
            "SELECT id FROM docs WHERE key IN (%s)" % ",".join("?" * len(titles)), titles
        ).fetchall() if titles else []
        for (dst,) in rows:
            if dst != src:
                out.append((src, dst))
    return out


def _flush(con, arts, refs, ftses, docs, edgelists):
    """Write one batch, pairing each article with its FTS row by rowid.

    A contentless FTS5 table stores no column values — `SELECT text FROM fts` is NULL —
    so the rowid is the *only* link between an article and its terms. It must be
    assigned explicitly here and preserved by the merge, otherwise search silently
    returns nothing after a merge (verified: joining by the key column cannot work).
    """
    if arts:
        pairs = []
        for row in arts:
            key = row[0]
            con.execute(
                "INSERT OR REPLACE INTO articles(key,slug,lang,vol,bin,item,md,html_bytes,md_bytes)"
                " VALUES(?,?,?,?,?,?,?,?,?)", row)
            rowid = con.execute("SELECT rowid FROM articles WHERE key=?", (key,)).fetchone()[0]
            pairs.append([key, rowid])
        by_key = {r[0]: r[1] for r in pairs}
        rows = [(by_key[k], k, v, b, i, t) for (k, v, b, i, t) in ftses if k in by_key]
        con.executemany("INSERT INTO fts_stage(rowid,key,vol,bin,item,text) VALUES(?,?,?,?,?,?)", rows)
        con.executemany("INSERT INTO fts(key,vol,bin,item,text,rowid) "
                        "SELECT key,vol,bin,item,text,rowid FROM fts_stage WHERE rowid=?",
                        [(r[0],) for r in rows])
    if refs:
        con.executemany("INSERT OR REPLACE INTO refs VALUES(?,?,?,?,?)", refs)
    if docs:
        con.executemany("INSERT OR REPLACE INTO docs VALUES(?,?,?,?,?,?,?,?,?)", docs)
    for src, targets in edgelists:
        con.executemany("INSERT OR IGNORE INTO edges VALUES(?,?)",
                        [(src, d) for d in set(targets)])
    con.commit()


def main():
    import argparse

    ap = argparse.ArgumentParser()
    ap.add_argument("--db", required=True)
    ap.add_argument("--lang", required=True)
    ap.add_argument("--limit", type=int, default=None, help="articles per volume (debug)")
    ap.add_argument("--jobs", type=int, default=0, help="accepted for symmetry; one pass")
    ap.add_argument("slob", nargs="+")
    a = ap.parse_args()
    os.makedirs(os.path.dirname(os.path.abspath(a.db)) or ".", exist_ok=True)
    build(a.db, a.slob, a.lang, a.jobs, a.limit)


if __name__ == "__main__":
    main()
