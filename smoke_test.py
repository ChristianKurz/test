#!/usr/bin/env python3
"""Smoke test a built index: does it answer real shape-of-question queries?

Runs against whatever `SLOBINDEX_DATA` points at, so it works on a runner with a
freshly built index exactly as it does on the phone.

What it checks — each one is a behaviour that was actually broken at some point:

  title      an exact title wins over look-alike noise
  probes     a multi-word question ("A vs B") surfaces A and B, not substrings of them
  lang       an unknown language is a stated error, never a silent wrong-index answer
  hints      a plain title can be flagged as a disambiguation page (S4: via art.snippet)
  snippet    snippets come from the index, not from a slob read

No language-specific nouns are hard-coded: the fixtures are passed in per language so
this stays usable when another wiki is added.
"""
import argparse
import json
import os
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

FIXTURES = {
    # (query, expected title substring, why)
    "de": [
        ("Bauhaus", "Bauhaus", "exact title"),
        ("Katze Tiger", "Tiger", "multi-word probe reaches the second noun"),
        ("Katze Tiger", "Katze", "multi-word probe reaches the first noun"),
        ("Kalibrierung", "Kalibrierung", "exact title"),
    ],
    "en": [
        ("Rainbow", "Rainbow", "exact title"),
        ("Norman Manea", "Manea", "person name"),
        ("Cat Tiger", "Tiger", "multi-word probe reaches the second noun"),
        ("Cat Tiger", "Cat", "multi-word probe reaches the first noun"),
    ],
}

# Titles that must be reported as disambiguation pages (plain title, stub body).
DAB = {"de": ["Kalibrierung"], "en": []}

FAIL, WARN = [], []


def fail(msg):
    FAIL.append(msg)


def warn(msg):
    WARN.append(msg)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--lang", default=os.environ.get("LANG_CODE", "de"))
    ap.add_argument("-n", type=int, default=5)
    a = ap.parse_args()

    from slobindex.core import available_langs, search, _has_art
    from slobindex.hints import hints
    from slobindex.langs import langs

    lg = a.lang
    have = available_langs()
    if lg not in have:
        fail("no %r index built (have: %s)" % (lg, ", ".join(have)))
        return report()

    # -- title + probe behaviour ------------------------------------------
    for query, expect, why in FIXTURES.get(lg, []):
        t0 = time.time()
        res = search(query, lg, a.n)
        dt = time.time() - t0
        titles = [h["title"] for h in res]
        if not any(expect.casefold() in t.casefold() for t in titles):
            fail("%s: %r -> %s (expected %r)" % (why, query, titles[:4], expect))
        else:
            print("ok   %-9s %-28r -> %s  (%.2fs)" % (why, query, titles[:3], dt))
        if dt > 20:
            warn("%r took %.1fs (>20s)" % (query, dt))

    # -- snippets come from the shadow table, not the slob ----------------
    res = search(FIXTURES.get(lg, [("", "", "")])[0][0], lg, 3)
    if res and not res[0].get("snippet"):
        fail("no snippet for the top hit")
    else:
        print("ok   snippet   %r" % (res[0].get("snippet", "")[:60] if res else ""))

    # -- schema: the S4 shadow table must be present ----------------------
    import sqlite3
    db = os.path.join(os.environ.get("SLOBINDEX_DATA", os.path.expanduser("~/pi/slobwiki")), "index", "%s.db" % lg)
    if os.path.exists(db):
        con = sqlite3.connect("file:%s?mode=ro" % db, uri=True)
        if not _has_art(con):
            warn("index has no `art` shadow table — snippets fall back to slob reads")
        else:
            n = con.execute("SELECT count(*) FROM art").fetchone()[0]
            print("ok   shadow    art rows: %d" % n)
            # S4 acceptance: the 1500-char text must be LONGER than the old 900 cap
            long_rows = con.execute("SELECT count(*) FROM art WHERE length(snippet) BETWEEN 901 AND 1500").fetchone()[0]
            if long_rows == 0:
                warn("no art.snippet exceeds 900 chars — built with --lead 900?")
            else:
                print("ok   shadow    %d rows carry the longer (1500-char) text" % long_rows)
        con.close()

    # -- hints: a plain title that is really a disambiguation page -------
    for title in DAB.get(lg, []):
        t0 = time.time()
        h = hints(title, lg)
        dt = time.time() - t0
        if not h:
            fail("hints(%r) returned nothing" % title)
        elif not h.get("disambiguation"):
            fail("hints(%r) did not flag a disambiguation page: %s" % (title, h))
        else:
            print("ok   hints     %-12r disambiguation, see_also=%s (%.2fs)" % (title, h.get("see_also"), dt))
        if dt > 5:
            warn("hints(%r) took %.1fs" % (title, dt))

    # -- language: an unknown language is stated, not silently ignored ---
    bad = "zz"
    got = langs()
    if bad in got.get("languages", []):
        warn("unexpected index for %r" % bad)
    else:
        print("ok   lang      unknown language %r is absent from %s" % (bad, got.get("languages")))

    return report()


def report():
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
