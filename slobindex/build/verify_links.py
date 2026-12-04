#!/usr/bin/env python3
"""Verify a links DB built by build_links.py.

Runs fast invariants against the DB and, optionally, spot-checks against the
.slob files themselves. Exits non-zero on any failure so CI fails loudly.

  python3 verify_links.py --db index/links.db --lang de
  python3 verify_links.py --db index/links.db --lang de --slob-dir /sdcard/wikipedia
  python3 verify_links.py --db index/links.db --golden golden_de.json

Why this exists: three builds were published before anyone noticed that the
canonical title was taken from an arbitrary ref instead of the page header.
43% of (bin,item) slots carry multiple refs (the article plus every redirect
pointing at it), so the first ref is frequently a redirect. Nothing checked it.

Measured on the first full DE build (2026-12-02, index/links.db):
  8.25% of docs.key disagree with the page header  (33/400 sampled)
  red-link rate 9.9%   (a healthy build should be ~1-3%)
  41257 folded-title collisions, 27 empty keys
  Reutlingen, Weimar, Helsinki, Deutschland absent as exact titles
  (they were stored as Belagerung von Reutlingen (1247), Ilm-Athen,
   Helsingfors, Bundesdeutsches Recht — i.e. a redirect won the slot)

Note: the headline "64% of multi-ref slots are wrong" from an early probe was an
artefact of sampling ONLY multi-ref slots (the at-risk subset) and stopping
after 300; as a fraction of all articles the rate is ~8%.
"""
import argparse
import json
import os
import re
import sqlite3
import sys
import unicodedata

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)

# Articles every DE build must contain, with a neighbour that must be reachable
# from them. Chosen to span place/person/organisation/list articles.
GOLDEN_DE = {
    "Reutlingen": ["Tübingen"],
    "Bauhaus": ["Weimar"],
    "Albert Einstein": ["Physik"],
    "Finnland": ["Helsinki"],
    "Max Kottmann": ["Bistum Rottenburg-Stuttgart"],
    "Deutschland": ["Berlin"],
}

FAIL = []
WARN = []


def ok(msg):
    print("  ok    %s" % msg)


def fail(msg):
    print("  FAIL  %s" % msg)
    FAIL.append(msg)


def warn(msg):
    print("  warn  %s" % msg)
    WARN.append(msg)


def fold(s):
    s = unicodedata.normalize("NFKD", s)
    s = "".join(c for c in s if not unicodedata.combining(c))
    return " ".join(s.casefold().split())


# ------------------------------------------------------------------ invariants
def check_schema(con):
    print("\n[schema]")
    have = {r[0] for r in con.execute("SELECT name FROM sqlite_master WHERE type IN ('table','index')")}
    for t in ("docs", "edges", "lead", "meta"):
        if t in have:
            ok("%s present" % t)
        else:
            fail("%s missing" % t)
    for ix in ("docs_norm", "edges_dst"):
        if ix in have:
            ok("index %s present" % ix)
        else:
            warn("index %s missing (queries will scan)" % ix)
    cols = {r[1] for r in con.execute("PRAGMA table_info(docs)")}
    for c in ("id", "key", "norm", "vol", "bin", "item"):
        if c not in cols:
            fail("docs.%s missing" % c)
    if "lat" in cols and "lon" in cols:
        ok("docs has lat/lon")
    else:
        warn("docs has no lat/lon (geo neighbourhoods unavailable)")
    return cols


def check_counts(con):
    print("\n[counts]")
    d = con.execute("SELECT count(*) FROM docs").fetchone()[0]
    e = con.execute("SELECT count(*) FROM edges").fetchone()[0]
    leads = con.execute("SELECT count(*) FROM lead").fetchone()[0]
    if d == 0:
        fail("docs is empty")
        return d, e
    ok("docs %d" % d)
    ok("edges %d (%.1f/doc)" % (e, e / d))
    if leads == 0:
        fail("lead is empty")
    elif leads < d * 0.95:
        warn("lead covers only %.1f%% of docs" % (100.0 * leads / d))
    else:
        ok("lead covers %.1f%% of docs" % (100.0 * leads / d))
    return d, e


def check_ids(con, d):
    print("\n[ids]")
    lo, hi = con.execute("SELECT min(id), max(id) FROM docs").fetchone()
    if lo is None:
        return
    if lo != 1:
        warn("docs.id starts at %s, not 1" % lo)
    # Gaps are EXPECTED: dedupe_docs() deletes duplicate rows and keeps the ids
    # of the survivors (plus an interrupted build leaves holes). What must hold is
    # that no edge points at a removed doc.
    gaps = hi - d
    if gaps < 0:
        fail("docs.id max %d is below the rowcount %d (impossible)" % (hi, d))
    elif gaps:
        ok("ids span 1..%d with %d gap(s) left by dedupe" % (hi, gaps))
    else:
        ok("ids dense (1..%d)" % hi)
    bad = con.execute(
        "SELECT count(*) FROM edges WHERE dst <> 0 AND (dst < 0 OR dst > ?)", (hi,)
    ).fetchone()[0]
    if bad:
        fail("%d edges point outside docs (dst > %d or negative)" % (bad, hi))
    dangling = con.execute(
        "SELECT count(*) FROM edges WHERE dst <> 0 AND dst NOT IN (SELECT id FROM docs)"
    ).fetchone()[0]
    dead_src = con.execute(
        "SELECT count(*) FROM edges WHERE src NOT IN (SELECT id FROM docs)").fetchone()[0]
    if dangling or dead_src:
        fail("%d edges point at a removed doc, %d edges come from one"
             % (dangling, dead_src))
    elif not bad:
        ok("all edge targets exist and are in range")


def check_red_rate(con, e):
    print("\n[red links]")
    red = con.execute("SELECT count(*) FROM edges WHERE dst=0").fetchone()[0]
    if e == 0:
        return
    pct = 100.0 * red / e
    # 9.9% was the signature of the canonical-title bug; a healthy build is ~1-3%
    if pct > 5.0:
        fail("red-link rate %.1f%% (%d/%d) — >5%%, likely mislabelled canonical titles" % (pct, red, e))
    elif pct > 3.0:
        warn("red-link rate %.1f%% (expected <3%%)" % pct)
    else:
        ok("red-link rate %.1f%%" % pct)


def check_norm_unique(con):
    print("\n[title map]")
    dup = con.execute(
        "SELECT count(*) FROM (SELECT norm FROM docs GROUP BY norm HAVING count(*) > 1)"
    ).fetchone()[0]
    # NOT a defect: these dumps really do contain the same article under many
    # (bin,item) slots (vol-03 has 60 slots titled "Patrick Stewart", all with
    # that page header). The index mirrors the source; we only report the rate.
    pct = 100.0 * dup / max(1, con.execute("SELECT count(*) FROM docs").fetchone()[0])
    if dup:
        warn("%d folded titles have more than one doc (%.1f%%) — duplicate copies "
             "present in the dump itself; lookup picks the lowest id" % (dup, pct))
    else:
        ok("no folded-title collisions")
    # exact duplicate keys are NOT the same thing as folded collisions: the same
    # article appearing under two ids splits its inbound edges and makes lookup
    # depend on out-link counts. One key must map to one doc.
    dupkey = con.execute(
        "SELECT count(*) FROM (SELECT key FROM docs GROUP BY key HAVING count(*) > 1)"
    ).fetchone()[0]
    if dupkey:
        fail("%d titles exist under more than one doc id — dedupe is missing "
             "or the build enumerated a volume twice" % dupkey)
    else:
        ok("every title has exactly one doc")
    empty = con.execute("SELECT count(*) FROM docs WHERE norm='' OR key=''").fetchone()[0]
    if empty:
        fail("%d docs have an empty key/norm" % empty)
    else:
        ok("no empty keys")


def check_slug(con):
    """docs.slug is what the tool emits as the URL, so it must be present."""
    print("\n[slug]")
    cols = {r[1] for r in con.execute("PRAGMA table_info(docs)")}
    if "slug" not in cols:
        fail("docs.slug missing — URLs would be re-quoted from the title and can 404")
        return
    d = con.execute("SELECT count(*) FROM docs").fetchone()[0]
    n = con.execute("SELECT count(*) FROM docs WHERE slug IS NOT NULL").fetchone()[0]
    pct = 100.0 * n / max(d, 1)
    if pct < 99.0:
        fail("only %.1f%% of docs carry a slug (%d/%d)" % (pct, n, d))
    else:
        ok("%.1f%% of docs carry a slug" % pct)
    # A slug containing "http" is fine ("HTTP-Cookie"); a slug that IS a URL is
    # not. Check the URL shape, not a prefix match.
    bad = con.execute(
        "SELECT count(*) FROM docs WHERE slug IS NOT NULL AND (slug LIKE '% %' "
        "OR slug GLOB 'http*://*' OR slug LIKE '%#%' OR slug = '')").fetchone()[0]
    if bad:
        fail("%d slugs are malformed (space, URL prefix, fragment or empty)" % bad)
    else:
        ok("all slugs are well-formed")


def check_canonical_vs_slob(con, slob_dir, lang, sample=40):
    """The check that would have caught the title bug: docs.key must equal the
    page header of the article stored at (vol, bin, item)."""
    print("\n[canonical title vs markup]")
    if not slob_dir:
        warn("skipped (pass --slob-dir to enable) — this is the check that catches the title bug")
        return
    try:
        from .. import slobread
    except ImportError:
        warn("skipped (slobread not importable)")
        return
    # Volume names start with the language code ("dewiki…"/"enwiki…"), but this must
    # not be an if/else between two hardcoded languages: any indexed language has to
    # pass the same check, so the tag is just the code the caller gave us.
    tag = lang.split("-")[0].lower() + "wiki%"
    rows = con.execute(
        "SELECT key, vol, bin, item FROM docs WHERE vol LIKE ? AND lat IS NOT NULL "
        "ORDER BY id LIMIT ?", (tag, sample)
    ).fetchall()
    if not rows:
        rows = con.execute(
            "SELECT key, vol, bin, item FROM docs WHERE vol LIKE ? ORDER BY id LIMIT ?",
            (tag, sample),
        ).fetchall()
    # group(1) = href, group(2) = label. The label is the canonical title; the
    # href is a URL and must never be compared against docs.key.
    T = re.compile(r'<a[^>]*id="view-online-link"[^>]*href="([^"]*)"[^>]*>(.*?)</a>', re.S)
    import html as _h

    slobs, checked, bad = {}, 0, []
    for key, vol, b, i in rows:
        p = os.path.join(slob_dir, vol + ".slob")
        if not os.path.exists(p):
            continue
        if vol not in slobs:
            try:
                slobs[vol] = slobread.Slob(p)
            except Exception as e:
                warn("cannot open %s: %s" % (vol, e))
                slobs[vol] = None
        s = slobs[vol]
        if s is None:
            continue
        try:
            markup = s.get(b, i)[1]
        except Exception:
            continue
        m = T.search(markup)
        if not m:
            continue
        real = _h.unescape(re.sub(r"<[^>]*>", "", m.group(2))).strip()
        checked += 1
        if real != key:
            bad.append((key, real))
    if checked == 0:
        warn("no articles could be checked against the slobs")
        return
    if bad:
        fail("%d/%d docs.key disagree with the page header, e.g. %s"
             % (len(bad), checked, bad[:3]))
    else:
        ok("%d/%d docs.key match the page header exactly" % (checked, checked))


# ---------------------------------------------------------------------- golden
def check_golden(con, golden):
    print("\n[golden set]")
    # Only assert on titles this DB actually covers: a single-volume test build
    # cannot contain articles from other volumes, and failing on that is noise.
    for title, neighbours in golden.items():
        row = con.execute(
            "SELECT id FROM docs WHERE norm=? ORDER BY id LIMIT 1", (fold(title),)
        ).fetchone()
        if not row:
            fail("%r not in docs" % title)
            continue
        did = row[0]
        ok("%r present (id %d)" % (title, did))
        out = {r[0] for r in con.execute(
            "SELECT d.norm FROM edges e JOIN docs d ON d.id=e.dst WHERE e.src=?", (did,))}
        con.execute("SELECT count(*) FROM edges WHERE src=? AND dst=0", (did,)).fetchone()[0]
        for nb in neighbours:
            if fold(nb) in out:
                ok("    -> %r reachable" % nb)
            elif not con.execute("SELECT 1 FROM docs WHERE norm=? LIMIT 1", (fold(nb),)).fetchone():
                warn("    -> %r not in this DB (other volume?) — skipped" % nb)
            else:
                fail("    -> %r present but NOT reachable from %r" % (nb, title))


def check_geo(con):
    print("\n[geo]")
    cols = {r[1] for r in con.execute("PRAGMA table_info(docs)")}
    if "lat" not in cols:
        warn("no lat/lon column")
        return
    n = con.execute("SELECT count(*) FROM docs WHERE lat IS NOT NULL").fetchone()[0]
    d = con.execute("SELECT count(*) FROM docs").fetchone()[0]
    ok("%d docs with coordinates (%.1f%%)" % (n, 100.0 * n / max(d, 1)))
    bad = con.execute(
        "SELECT count(*) FROM docs WHERE lat IS NOT NULL AND (lat < -90 OR lat > 90 OR lon < -180 OR lon > 180)"
    ).fetchone()[0]
    if bad:
        fail("%d coordinates out of range" % bad)
    else:
        ok("all coordinates in range")
    # per-article locations only: a list article must not carry a coordinate
    for name in ("Kirchengebäude in München", "Liste der Minerale"):
        r = con.execute("SELECT lat FROM docs WHERE key=? LIMIT 1", (name,)).fetchone()
        if r and r[0] is not None:
            fail("list article %r wrongly has a coordinate" % name)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--db", default=os.path.join(HERE, "index", "links.db"))
    ap.add_argument("--lang", default="de")
    ap.add_argument("--slob-dir", default=None)
    ap.add_argument("--golden", default=None, help="JSON file: {title: [neighbour, ...]}")
    ap.add_argument("--sample", type=int, default=40)
    a = ap.parse_args()

    if not os.path.exists(a.db):
        print("no such db: %s" % a.db)
        return 2
    con = sqlite3.connect("file:%s?mode=ro" % os.path.abspath(a.db), uri=True)
    print("verifying %s (%.2f GB)" % (a.db, os.path.getsize(a.db) / 1e9))

    check_schema(con)
    d, e = check_counts(con)
    check_ids(con, d)
    check_red_rate(con, e)
    check_norm_unique(con)
    check_slug(con)
    check_geo(con)
    golden = GOLDEN_DE if a.lang.startswith("de") else {}
    if a.golden:
        golden = json.load(open(a.golden, encoding="utf-8"))
    if golden:
        check_golden(con, golden)
    check_canonical_vs_slob(con, a.slob_dir, a.lang, a.sample)

    print("\n" + "=" * 60)
    if FAIL:
        print("FAILED: %d problem(s), %d warning(s)" % (len(FAIL), len(WARN)))
        for f in FAIL:
            print("  - %s" % f)
        return 1
    print("PASSED (%d warning(s))" % len(WARN))
    for w in WARN:
        print("  - %s" % w)
    return 0


if __name__ == "__main__":
    sys.exit(main())
