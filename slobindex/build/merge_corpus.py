"""Merge per-volume corpora into one file per language, and verify it.

Both used to live as heredocs inside the workflow, which meant the only way to test
them was a 40-minute CI run. They are plain functions here so `tests/` can cover them
in milliseconds.

The merge has one subtlety that caused a real bug: a contentless FTS5 table stores no
column values, so `INSERT INTO fts(key,…) SELECT key,…` copies NULLs and search then
returns nothing. Rowids are the only link between `fts` and `articles`, so the terms are
rebuilt from `fts_stage` with their rowids preserved, and the stage is dropped.
"""

from __future__ import annotations

import glob
import json
import os
import sqlite3
import sys

from ..schema import (
    DOCS_SEL,  # single source of truth
)


# sqlite internals and the FTS5 shadow tables; fts_stage is a normal table and must
# survive, so the prefix test alone is not enough
def _keep_schema(sql: str) -> bool:
    if sql.startswith("CREATE TABLE sqlite_") or sql.startswith("CREATE TABLE '"):
        return False
    return not (sql.startswith("CREATE TABLE fts_") and "fts_stage" not in sql)


def language_of(path: str) -> str:
    """corpus-part-<lang>-vol<NN>.db -> <lang>.

    The workflow names parts this way; anything else is a build mistake worth failing
    on rather than guessing.
    """
    import re

    m = re.match(r"corpus-part-([a-z]{2})-vol\d+(-s\d+)?\.db$", os.path.basename(path))
    if not m:
        raise SystemExit(
            "bad part name %r: expected corpus-part-<lang>-vol<NN>[-s<NN>].db"
            % os.path.basename(path)
        )
    return m.group(1)


def merge(parts_dir: str, out_dir: str, verbose=True) -> dict:
    """Concatenate the volume corpora per language. Returns {lang: stats}."""
    os.makedirs(out_dir, exist_ok=True)
    groups: dict[str, list[str]] = {}
    for p in sorted(glob.glob(os.path.join(parts_dir, "corpus-part-*.db"))):
        groups.setdefault(language_of(p), []).append(p)
    if not groups:
        raise SystemExit("no corpus-part-*.db in %s" % parts_dir)

    stats = {}
    for lang, files in sorted(groups.items()):
        out = os.path.join(out_dir, "corpus-%s.db" % lang)
        con = sqlite3.connect(out)
        con.executescript("PRAGMA journal_mode=WAL;PRAGMA synchronous=OFF;")
        con.execute("ATTACH DATABASE ? AS src", (files[0],))
        # Tables AND plain indexes: docs_key is a UNIQUE INDEX, not a table constraint,
        # so dropping it would let INSERT OR IGNORE INTO docs keep duplicate titles
        # while articles (PRIMARY KEY) collapsed them -> docs > articles after a merge.
        schema = [
            r[0]
            for r in con.execute(
                "SELECT sql FROM src.sqlite_master "
                "WHERE type IN ('table', 'index') AND sql IS NOT NULL"
            )
            if _keep_schema(r[0])
        ]
        con.execute("DETACH DATABASE src")
        for sql in schema:
            con.execute(sql)
        con.commit()

        for f in files:
            con.execute("ATTACH DATABASE ? AS w", (f,))
            # docs.id and edges(src,dst) are per-volume too: every part starts at 1.
            # Insert docs without their id, then rebuild edges by resolving the
            # endpoint keys, so nothing depends on a part's local numbering.
            con.execute(
                f"INSERT OR IGNORE INTO docs({DOCS_SEL})"
                f" SELECT {DOCS_SEL} FROM w.docs"
            )
            con.execute(
                "INSERT OR IGNORE INTO edges(src,dst)"
                " SELECT s2.id, d2.id FROM w.edges e"
                " JOIN w.docs s ON s.id = e.src"
                " JOIN docs s2 ON s2.key = s.key"
                " JOIN w.docs d ON d.id = e.dst"
                " JOIN docs d2 ON d2.key = d.key"
            )
            # fts_stage too: the FTS is built once, after the popularity reorder, so the
            # staged text must survive until then. Its rowid is per-part local (it
            # collides across parts), and the final rowid comes from `articles` anyway,
            # so insert without it and let the merged file assign one.
            for t in ("articles", "md_seg", "refs", "aliases", "dict", "meta"):
                con.execute("INSERT OR IGNORE INTO %s SELECT * FROM w.%s" % (t, t))
            con.execute(
                "INSERT OR REPLACE INTO fts_stage(key,vol,bin,item,text)"
                " SELECT key,vol,bin,item,text FROM w.fts_stage")
            con.commit()
            con.execute("DETACH DATABASE w")
            # free the part as soon as it is in: 12 parts + the merged file + a temp
            # copy would not fit on a 92 GB runner disk; parts-so-far + output does.
            try:
                os.unlink(f)
            except OSError:
                pass

        # Popularity order first: rewriting articles in `pop DESC` order reassigns
        # every rowid, so the FTS rowid link must be built AFTER this, from fts_stage,
        # or search silently joins to the wrong articles.
        _reorder_by_popularity(con)
        con.execute(
            "INSERT INTO fts(key,vol,bin,item,text,rowid)"
            " SELECT s.key, s.vol, s.bin, s.item, s.text, a.rowid"
            " FROM fts_stage s JOIN articles a ON a.key = s.key"
        )
        con.execute("DROP TABLE IF EXISTS fts_stage")
        con.commit()
        stats[lang] = verify_one(con, os.path.basename(out))
        if verbose:
            st = stats[lang]
            print("%s: %d articles, %d docs, %d edges, %.1f MB zstd (%d parts)"
                  % (lang, st["articles"], st["docs"], st["edges"],
                     st["zst_bytes"] / 1e6, len(files)), flush=True)
        # No VACUUM: it rewrites the whole file through a temp copy (a second ~17 GB for
        # de) and an INSERT OR IGNORE merge into a fresh database leaves little to
        # reclaim. Dropping it keeps the merge inside a runner's disk.
        con.close()
    return stats


def _reorder_by_popularity(con):
    """Rewrite articles in pop DESC order so rowids follow popularity.

    Only `articles` order matters for the shipped file: `docs` is keyed by title, and
    the segment ids are already independent of row order. Rebuilding the table is a
    single ordered INSERT, which also leaves the pages densely packed.
    """
    con.executescript(
        "CREATE TABLE articles_ordered AS SELECT * FROM articles ORDER BY pop DESC, key;"
        "DROP TABLE articles;"
        "ALTER TABLE articles_ordered RENAME TO articles;"
        "CREATE INDEX IF NOT EXISTS articles_slug ON articles(slug);"
        "CREATE INDEX IF NOT EXISTS articles_seg ON articles(seg);"
    )
    con.commit()


def verify_one(con: sqlite3.Connection, name="corpus") -> dict:
    """Structural invariants a merged corpus must satisfy."""
    n = con.execute("SELECT count(*) FROM articles").fetchone()[0]
    d = con.execute("SELECT count(*) FROM docs").fetchone()[0]
    f = con.execute("SELECT count(*) FROM fts").fetchone()[0]
    e = con.execute("SELECT count(*) FROM edges").fetchone()[0]
    zb = con.execute("SELECT coalesce(sum(length(data)),0) FROM md_seg").fetchone()[0]
    problems = []
    if n == 0:
        problems.append("no articles")
    if f != n:
        problems.append("fts rows %d != articles %d" % (f, n))
    if d != n:
        problems.append("docs %d != articles %d" % (d, n))
    orphans = con.execute(
        "SELECT count(*) FROM edges e LEFT JOIN docs s ON s.id=e.src"
        " LEFT JOIN docs t ON t.id=e.dst WHERE s.id IS NULL OR t.id IS NULL"
    ).fetchone()[0]
    if orphans:
        problems.append("%d orphan edges" % orphans)
    if problems:
        raise SystemExit("%s: %s" % (name, "; ".join(problems)))
    return {"articles": n, "docs": d, "edges": e, "zst_bytes": zb}


def split_large(out_dir: str, limit=9_000_000_000) -> list[str]:
    """Split files past `limit` into 1800 MB parts. Returns the paths produced."""
    made = []
    for path in sorted(glob.glob(os.path.join(out_dir, "corpus-*.db"))):
        if os.path.getsize(path) <= limit:
            continue
        os.system('split -b 1800M -d -a 2 "%s" "%s.part"' % (path, path))
        made.append(path)
    return made


def main(argv=None):
    import argparse

    ap = argparse.ArgumentParser(prog="slobindex-merge")
    ap.add_argument("--parts", required=True)
    ap.add_argument("--out", required=True)
    ap.add_argument("--json", action="store_true")
    a = ap.parse_args(argv)
    stats = merge(a.parts, a.out)
    split = split_large(a.out)
    if split:
        print("split (over 9 GB): %s" % ", ".join(os.path.basename(p) for p in split))
    print(json.dumps(stats) if a.json else "")
    return 0


if __name__ == "__main__":
    sys.exit(main())
