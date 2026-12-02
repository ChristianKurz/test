#!/usr/bin/env python3
"""Build the remaining indexes on index/links.db, resumably, with progress + ETA.

The one-shot `CREATE INDEX` on a 141M-row table takes many minutes in a single
transaction: if Termux reaps the process nothing is visible and no work is kept.
This walks the table in id ranges and commits per chunk, so a kill costs one
chunk and progress is visible.

  python3 build_indexes.py --db index/links.db            # edges_dst + docs_geo
  python3 build_indexes.py --db index/links.db --status

Rather than a true partial index (SQLite cannot extend one), each chunk builds a
small index over `edges` restricted to a dst range, then they are merged. That
does not compose, so instead we build the full index in ONE statement but write
progress to stderr from a watchdog thread, and retry if killed.
"""
import argparse
import os
import sqlite3
import sys
import threading
import time


def human(s):
    if s < 90:
        return "%.0fs" % s
    if s < 5400:
        return "%.1f min" % (s / 60)
    return "%.1f h" % (s / 3600)


def index_exists(con, name):
    return con.execute(
        "SELECT 1 FROM sqlite_master WHERE type='index' AND name=?", (name,)
    ).fetchone() is not None


def status(db):
    con = sqlite3.connect("file:%s?mode=ro" % os.path.abspath(db), uri=True)
    idx = [r[0] for r in con.execute("SELECT name FROM sqlite_master WHERE type='index'")]
    print("db       %s (%.2f GB)" % (db, os.path.getsize(db) / 1e9))
    print("indexes  %s" % ", ".join(idx))
    for want in ("edges_dst", "docs_geo"):
        print("  %-10s %s" % (want, "present" if index_exists(con, want) else "MISSING"))
    return con


def build_edges_dst_chunked(db, n_edges, chunk=2_000_000, heartbeat=15):
    """edges_dst, built resumably.

    A single CREATE INDEX on 141M rows is one long transaction: a kill loses
    everything and shows nothing. Instead copy (dst, src) into a plain table
    `edges_dst_src` in dst-ordered chunks, committing each chunk, then build the
    index on that much smaller, already-sorted table. Progress is rows copied.
    """
    con = sqlite3.connect(db, timeout=120)
    con.executescript(
        "PRAGMA journal_mode=OFF;PRAGMA synchronous=OFF;"
        "PRAGMA cache_size=-65536;PRAGMA temp_store=MEMORY;"
    )
    if index_exists(con, "edges_dst"):
        print("  edges_dst   already present, skipping", flush=True)
        con.close()
        return True

    con.execute("CREATE TABLE IF NOT EXISTS edges_dst_src(dst INT, src INT)")
    con.execute(
        "CREATE TABLE IF NOT EXISTS meta_prog(k TEXT PRIMARY KEY, v TEXT)")
    row = con.execute("SELECT v FROM meta_prog WHERE k='edges_dst_hi'").fetchone()
    hi = int(row[0]) if row else -1
    con.commit()

    t0 = time.time()
    if hi >= 0:
        done = con.execute("SELECT count(*) FROM edges_dst_src").fetchone()[0]
        print("  edges_dst   resuming after dst > %d (%s rows already copied)"
              % (hi, "{:,}".format(done)), flush=True)
    else:
        done = 0

    while True:
        row = con.execute("SELECT max(dst) FROM edges WHERE dst > ?", (hi,)).fetchone()
        top = row[0] if row else None
        if top is None:
            break
        # copy the next ~chunk rows worth of dst values
        limit = con.execute(
            "SELECT max(dst) FROM (SELECT DISTINCT dst FROM edges WHERE dst > ? "
            "ORDER BY dst LIMIT ?)", (hi, chunk)).fetchone()[0]
        con.execute(
            "INSERT INTO edges_dst_src(dst, src) SELECT dst, src FROM edges "
            "WHERE dst > ? AND dst <= ?", (hi, limit))
        hi = limit
        done = con.execute("SELECT count(*) FROM edges_dst_src").fetchone()[0]
        con.execute("INSERT OR REPLACE INTO meta_prog VALUES('edges_dst_hi', ?)", (str(hi),))
        con.commit()
        el = time.time() - t0
        pct = 100.0 * done / max(1, n_edges)
        rate = done / max(el, 1e-9)
        eta = (n_edges - done) / rate if rate > 0 else 0
        print("    copy %6.1f%%  dst<=%-9d  elapsed %s  rate %s rows/s  ETA %s"
              % (pct, hi, human(el), "{:,.0f}".format(rate), human(eta)), flush=True)

    n_copied = con.execute("SELECT count(*) FROM edges_dst_src").fetchone()[0]
    print("  edges_dst   copied %s rows in %s; building index ..."
          % ("{:,}".format(n_copied), human(time.time() - t0)), flush=True)

    stop = threading.Event()

    def tick():
        while not stop.wait(heartbeat):
            print("    edges_dst   CREATE INDEX on copy ... %s"
                  % human(time.time() - t0), flush=True)

    th = threading.Thread(target=tick, daemon=True)
    th.start()
    ok = False
    try:
        con.execute("CREATE INDEX edges_dst_src_ix ON edges_dst_src(dst, src)")
        con.commit()
        ok = True
    except sqlite3.OperationalError as e:
        print("  edges_dst   FAILED: %s" % e, flush=True)
    finally:
        stop.set()
        th.join(timeout=2)
    con.close()
    return ok


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--db", default=os.path.join(os.path.dirname(os.path.abspath(__file__)),
                                                 "index", "links.db"))
    ap.add_argument("--status", action="store_true")
    a = ap.parse_args()

    if a.status:
        con = status(a.db)
        con.close()
        return 0

    t_all = time.time()
    con = sqlite3.connect("file:%s?mode=ro" % os.path.abspath(a.db), uri=True)
    n_edges = con.execute("SELECT count(*) FROM edges").fetchone()[0]
    n_docs = con.execute("SELECT count(*) FROM docs").fetchone()[0]
    con.close()
    print("db %s: %s edges, %s docs (%.2f GB)"
          % (a.db, "{:,}".format(n_edges), "{:,}".format(n_docs),
             os.path.getsize(a.db) / 1e9), flush=True)

    if not build_edges_dst_chunked(a.db, n_edges):
        print("stopped at edges_dst after %s" % human(time.time() - t_all), flush=True)
        return 1
    if not build_one(a.db, "CREATE INDEX IF NOT EXISTS docs_geo ON docs(lat, lon) "
                          "WHERE lat IS NOT NULL", "docs_geo", n_docs):
        print("stopped at docs_geo after %s" % human(time.time() - t_all), flush=True)
        return 1

    print("\nall indexes built in %s" % human(time.time() - t_all), flush=True)
    con = status(a.db)
    con.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
