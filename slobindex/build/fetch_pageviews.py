"""Build a pageviews (popularity) file for one language.

Reads a monthly `pageview_complete` bz2 (all wikis in one file) and emits
`title<TAB>daily-total` for the chosen wiki, summed over the month, to feed
`build_corpus --popularity`.

The monthly file is ~4 GB compressed and is bz2, so it is streamed and filtered — the
whole file is never held in memory, and only rows for the target wiki are kept.

  python3 -m slobindex.build.fetch_pageviews --lang de --month 2026-11 --out views-de.tsv

Output is most-viewed-first, so `sort` in build_corpus is already correct.
"""
from __future__ import annotations

import argparse
import bz2
import sys
import time
import urllib.request

BASE = "https://dumps.wikimedia.org/other/pageview_complete/monthly"
UA = "slobindex/1.0 (offline wikipedia)"

# Rows are: wiki \t title \t pageid? \t daily_total \t hourly. 2020+ has a page id, in
# which case the daily total is the 4th field; earlier rows have 5 fields (no page id)
# and the total is also the 4th (page id absent). Reading by field position is fragile,
# so split on tab and take the LAST numeric-ish field as the total, hourly excluded.
def _parse_total(fields):
    # fields: [wiki, title, (pageid), daily_total, hourly]
    # hourly is a letter string (A..X); daily_total is the only integer among the last two.
    for f in reversed(fields[1:]):
        try:
            return int(f)
        except ValueError:
            continue
    return 0


def fetch(lang, month, out_path):
    wiki = "%s.wikipedia" % lang
    match = "%s.wikipedia" % lang
    # path is /monthly/<year>/<year-month>/pageviews-<yyyymm>-user.bz2
    year = month.split("-")[0]
    url = "%s/%s/%s/pageviews-%s-user.bz2" % (BASE, year, month, month.replace("-", ""))
    print("url=%s" % url, flush=True)
    print("streaming %s filtering %s -> %s" % (url, wiki, out_path), flush=True)

    totals = {}
    t0 = time.time()
    n = 0
    keep = 0
    req = urllib.request.Request(url, headers={"User-Agent": UA})
    resp = urllib.request.urlopen(req, timeout=120)
    decomp = bz2.BZ2Decompressor()
    buf = b""
    try:
        while True:
            chunk = resp.read(1 << 20)
            if not chunk:
                break
            buf += decomp.decompress(chunk)
            # process complete lines; keep the tail for the next read
            while b"\n" in buf:
                line, buf = buf.split(b"\n", 1)
                if not line:
                    continue
                n += 1
                fields = line.decode("utf-8", "replace").split("\t")
                if len(fields) < 2 or fields[0] != match:
                    continue
                total = _parse_total(fields)
                if total <= 0:
                    continue
                totals[fields[1]] = totals.get(fields[1], 0) + total
                keep += 1
            if n % 5_000_000 == 0:
                print("  %d rows, %d kept (%.0fs)" % (n, keep, time.time() - t0), flush=True)
    finally:
        resp.close()

    # most-viewed first
    ranked = sorted(totals.items(), key=lambda kv: kv[1], reverse=True)
    with open(out_path, "w", encoding="utf-8") as f:
        for title, total in ranked:
            f.write("%s\t%d\n" % (title, total))
    print("wrote %s: %d titles (%.0fs)" % (out_path, len(ranked), time.time() - t0), flush=True)
    return len(ranked)


def main(argv=None):
    ap = argparse.ArgumentParser(prog="slobindex-fetch-pageviews")
    ap.add_argument("--lang", default="de")
    ap.add_argument("--month", required=True, help="YYYY-MM")
    ap.add_argument("--out", required=True)
    a = ap.parse_args(argv)
    fetch(a.lang, a.month, a.out)
    return 0


if __name__ == "__main__":
    sys.exit(main())
