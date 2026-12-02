#!/usr/bin/env python3
"""Build the remaining indexes on a links DB, with progress and an ETA.

  python3 build_indexes.py --db links.db
  python3 build_indexes.py --db links.db --status

`edges` is a WITHOUT ROWID table keyed (src, dst) and holds ~141M rows for German
Wikipedia, so `edges_dst` is by far the expensive step. SQLite does it in one
optimised external sort; chunking it by hand is not possible (there is no rowid
to range over), which is why this does not try.

Note on an earlier revision: this file used to contain a chunked copy-into-
`edges_dst_src` variant. It could never work for the reason above and it also
deleted the `build_one` helper that the final step called, so builds failed with
`NameError: name 'build_one' is not defined` *after* the expensive index had
successfully been created. Both are fixed here.
"""
import argparse
import os
import sqlite3
import sys
import threading
import time


def human(sec):
    if sec < 90:
        return "%.0fs" % sec
    if sec < 5400:
        return "%.1f min" % (sec / 60)
    return "%.1f h" % (sec / 3600)


def connect(db, readonly=False):
    if readonly:
        return sqlite3.connect("file:%s?mode=ro" % os.path.abspath(db), uri=True, timeout=60)
    con = sqlite3.connect(os.path.abspath(db), timeout=120)
    con.executescript(
        "PRAGMA journal_mode=OFF;PRAGMA synchronous=OFF;"
        "PRAGMA cache_size=-65536;PRAGMA temp_store=MEMORY;"
    )
    return con


def index_exists(con, name):
    return con.execute(
        "SELECT 1 FROM sqlite_master WHERE type='index' AND name=?", (name,)
    ).fetchone() is not None


def table_exists(con, name):
    return con.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (name,)
    ).fetchone() is not None


def build_one(db, stmt, name, approx_rows, heartbeat=20):
    """Run one CREATE INDEX, printing a heartbeat so a long sort never looks hung."""
    con = connect(db)
    try:
        if index_exists(con, name):
            print("  %-10s already present" % name, flush=True)
            return True

        t0 = time.time()
        stop = threading.Event()

        def tick():
            while not stop.wait(heartbeat):
                print("    %-10s building over ~%s rows ... %s elapsed"
                      % (name, "{:,}".format(approx_rows), human(time.time() - t0)),
                      flush=True)

        th = threading.Thread(target=tick, daemon=True)
        th.start()
        try:
            con.execute(stmt)
            con.commit()
            print("  %-10s done in %s" % (name, human(time.time() - t0)), flush=True)
            return True
        except sqlite3.Error as e:
            print("  %-10s FAILED: %s" % (name, e), flush=True)
            return False
        finally:
            stop.set()
            th.join(timeout=2)
    finally:
        con.close()


def status(db):
    con = connect(db, readonly=True)
    print("db       %s (%.2f GB)" % (db, os.path.getsize(db) / 1e9))
    idx = sorted(r[0] for r in con.execute(
        "SELECT name FROM sqlite_master WHERE type='index'"))
    print("indexes  %s" % ", ".join(idx))
    for want in ("edges_dst", "docs_geo"):
        print("  %-10s %s" % (want, "present" if index_exists(con, want) else "MISSING"))
    tbl = sorted(r[0] for r in con.execute(
        "SELECT name FROM sqlite_master WHERE type='table'"))
    print("tables   %s" % ", ".join(tbl))
    for junk in ("edges_dst_src", "meta_prog"):
        if junk in tbl:
            print("  note: leftover scratch table %r (safe to DROP)" % junk)
    con.close()


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--db", default=os.path.join(os.path.dirname(os.path.abspath(__file__)),
                                                 "index", "links.db"))
    ap.add_argument("--status", action="store_true")
    a = ap.parse_args()

    if not os.path.exists(a.db):
        print("no such db: %s" % a.db)
        return 2
    if a.status:
        status(a.db)
        return 0

    con = connect(a.db, readonly=True)
    n_edges = con.execute("SELECT count(*) FROM edges").fetchone()[0]
    n_docs = con.execute("SELECT count(*) FROM docs").fetchone()[0]
    con.close()
    print("db %s: %s edges, %s docs (%.2f GB)"
          % (a.db, "{:,}".format(n_edges), "{:,}".format(n_docs),
             os.path.getsize(a.db) / 1e9), flush=True)

    t0 = time.time()
    steps = [
        ("edges_dst", "CREATE INDEX IF NOT EXISTS edges_dst ON edges(dst, src)", n_edges),
        ("docs_geo",
         "CREATE INDEX IF NOT EXISTS docs_geo ON docs(lat, lon) WHERE lat IS NOT NULL",
         n_docs),
    ]
    for name, stmt, rows in steps:
        if not build_one(a.db, stmt, name, rows):
            print("stopped at %s after %s" % (name, human(time.time() - t0)), flush=True)
            return 1

    print("\nall indexes ready in %s" % human(time.time() - t0), flush=True)
    status(a.db)
    return 0


if __name__ == "__main__":
    sys.exit(main())
