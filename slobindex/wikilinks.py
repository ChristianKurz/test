#!/usr/bin/env python3
"""Query layer for the links index built by build_links.py.

  python3 wikilinks.py find  "Reutl"            # title prefix -> doc ids
  python3 wikilinks.py links "Reutlingen"       # what it links to
  python3 wikilinks.py back  "Reutlingen"       # what links to it
  python3 wikilinks.py map   "Reutlingen"       # both, reciprocal neighbours first

`map` is the point: the LLM proposes a title, and gets back the surrounding
topic space ranked by graph structure (a neighbour that also links back to the
article is a stronger association than a one-way link).
"""
import argparse
import os
import sqlite3
import sys
import time
import unicodedata

HERE = os.path.dirname(os.path.abspath(__file__))


def fold(s):
    s = unicodedata.normalize("NFKD", s)
    s = "".join(c for c in s if not unicodedata.combining(c))
    return " ".join(s.casefold().split())


def connect(db):
    con = sqlite3.connect("file:%s?mode=ro" % db, uri=True)
    con.execute("PRAGMA cache_size=-16384")
    return con


def resolve(con, title):
    """Title -> (id, key). Exact match first, then shortest prefix match."""
    qf = fold(title)
    r = con.execute("SELECT id,key FROM docs WHERE norm=? ORDER BY id LIMIT 1", (qf,)).fetchone()
    if r:
        return r
    return con.execute(
        "SELECT id,key FROM docs WHERE norm>=? AND norm<? ORDER BY length(norm), id LIMIT 1",
        (qf, qf + "\U0010ffff"),
    ).fetchone()


def lead_of(con, did, n=200):
    r = con.execute("SELECT text FROM lead WHERE doc=? LIMIT 1", (did,)).fetchone()
    if not r:
        return ""
    return r[0][:n] + ("…" if len(r[0]) > n else "")


def cmd_find(con, prefix, limit):
    qf = fold(prefix)
    rows = con.execute(
        "SELECT id,key FROM docs WHERE norm>=? AND norm<? ORDER BY norm LIMIT ?",
        (qf, qf + "\U0010ffff", limit),
    ).fetchall()
    print("== prefix %r: %d hit(s)" % (prefix, len(rows)))
    for did, key in rows:
        print("   %6d  %s" % (did, key))
    return 0


def cmd_links(con, title, limit):
    r = resolve(con, title)
    if not r:
        print("not found:", title)
        return 1
    did, key = r
    rows = con.execute(
        "SELECT d.id,d.key FROM edges e LEFT JOIN docs d ON d.id=e.dst "
        "WHERE e.src=? ORDER BY d.key IS NULL, d.key LIMIT ?",
        (did, limit),
    ).fetchall()
    n = con.execute("SELECT count(*) FROM edges WHERE src=?", (did,)).fetchone()[0]
    print("== %s  (doc %d, %d outgoing)\n" % (key, did, n))
    for d, k in rows:
        print("   -> %s" % (k if k else "<red link / not in volume>"))
    return 0


def cmd_back(con, title, limit):
    r = resolve(con, title)
    if not r:
        print("not found:", title)
        return 1
    did, key = r
    n = con.execute("SELECT count(*) FROM edges WHERE dst=?", (did,)).fetchone()[0]
    rows = con.execute(
        "SELECT d.id,d.key FROM edges e JOIN docs d ON d.id=e.src "
        "WHERE e.dst=? ORDER BY d.key LIMIT ?",
        (did, limit),
    ).fetchall()
    print("== %s  (doc %d, %d inbound)\n" % (key, did, n))
    for _d, k in rows:
        print("   <- %s" % k)
    return 0


def cmd_map(con, title, limit):
    r = resolve(con, title)
    if not r:
        print("not found:", title)
        return 1
    did, key = r
    out = con.execute(
        "SELECT d.id,d.key FROM edges e JOIN docs d ON d.id=e.dst WHERE e.src=?", (did,)
    ).fetchall()
    back = {d for (d,) in con.execute("SELECT src FROM edges WHERE dst=?", (did,))}
    nout_unres = con.execute("SELECT count(*) FROM edges WHERE src=? AND dst=0", (did,)).fetchone()[0]
    reciprocal = [(d, k) for d, k in out if d in back]
    onward = [(d, k) for d, k in out if d not in back]

    print("== %s  (doc %d)" % (key, did))
    print("   %d outbound (%d unresolved), %d inbound, %d reciprocal"
          % (len(out), nout_unres, len(back), len(reciprocal)))
    ld = lead_of(con, did)
    if ld:
        print("   %s" % ld)
    print()
    for label, group in (("reciprocal (strong)", reciprocal), ("outbound", onward)):
        if not group:
            continue
        print("  %s:" % label)
        for _d, k in group[:limit]:
            print("     %-46s" % k)
        if len(group) > limit:
            print("     … %d more" % (len(group) - limit))
    return 0


def cmd_near(con, title, limit, radius_km):
    """Articles whose own coordinate lies within radius_km (locality neighbourhood)."""
    r = resolve(con, title)
    if not r:
        print("not found:", title)
        return 1
    did, key = r
    la, lo = con.execute("SELECT lat,lon FROM docs WHERE id=?", (did,)).fetchone()
    if la is None:
        print("%s has no coordinate (not a place article)" % key)
        return 1
    # cheap bounding box in degrees, then exact haversine
    dlat = radius_km / 111.0
    dlon = radius_km / max(1e-6, 111.0 * abs(__import__("math").cos(__import__("math").radians(la))))
    rows = con.execute(
        "SELECT id,key,lat,lon FROM docs WHERE lat BETWEEN ? AND ? AND lon BETWEEN ? AND ?",
        (la - dlat, la + dlat, lo - dlon, lo + dlon),
    ).fetchall()
    import math
    out = []
    for d, k, la2, lo2 in rows:
        if d == did:
            continue
        p1, p2 = math.radians(la), math.radians(la2)
        dp, dl = p2 - p1, math.radians(lo2 - lo)
        a = math.sin(dp / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
        km = 6371.0 * 2 * math.asin(math.sqrt(a))
        if km <= radius_km:
            out.append((km, k))
    out.sort()
    print("== %s  (%.4f, %.4f)  %d article(s) within %.0f km"
          % (key, la, lo, len(out), radius_km))
    for km, k in out[:limit]:
        print("   %6.1f km  %s" % (km, k))
    return 0


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--db", default=os.path.join(HERE, "index", "links.db"))
    ap.add_argument("--limit", type=int, default=15)
    ap.add_argument("--radius", type=float, default=10.0)
    ap.add_argument("cmd", choices=["find", "links", "back", "map", "near"])
    ap.add_argument("title")
    a = ap.parse_args()
    con = connect(a.db)
    t = time.time()
    fn = {"find": lambda: cmd_find(con, a.title, a.limit),
          "links": lambda: cmd_links(con, a.title, a.limit),
          "back": lambda: cmd_back(con, a.title, a.limit),
          "map": lambda: cmd_map(con, a.title, a.limit),
          "near": lambda: cmd_near(con, a.title, a.limit, a.radius)}[a.cmd]
    rc = fn()
    print("\n[%.1f ms]" % ((time.time() - t) * 1000))
    return rc


if __name__ == "__main__":
    sys.exit(main())
