#!/usr/bin/env python3
"""Fetch .slob volumes from the RWTH Aachen aarddict mirror.

  python3 fetch_slobs.py --lang de --dest /tmp/slobs            # all volumes
  python3 fetch_slobs.py --lang de --dest /tmp/slobs --volume 01
  python3 fetch_slobs.py --url <dir-url> --list

Resumable (HTTP Range), verifies size, and reports progress with an ETA so a
long download never looks like a hang.
"""
import argparse
import os
import sys
import time
import urllib.request
from html.parser import HTMLParser

MIRROR = "https://ftp.halifax.rwth-aachen.de/aarddict"
UA = "Mozilla/5.0 (compatible; slob-fetch/1.0)"


class Links(HTMLParser):
    def __init__(self):
        super().__init__()
        self.hrefs = []

    def handle_starttag(self, tag, attrs):
        if tag == "a":
            for k, v in attrs:
                if k == "href":
                    self.hrefs.append(v)


def dir_url(lang, dump):
    return "%s/%swiki/%swiki%s-vol-slob/" % (MIRROR, lang, lang, dump)


def list_files(url):
    req = urllib.request.Request(url, headers={"User-Agent": UA})
    with urllib.request.urlopen(req, timeout=60) as r:
        html = r.read().decode("utf-8", "replace")
    p = Links()
    p.feed(html)
    return sorted(h for h in p.hrefs if h.endswith(".slob"))


def remote_size(url):
    req = urllib.request.Request(url, method="HEAD", headers={"User-Agent": UA})
    with urllib.request.urlopen(req, timeout=60) as r:
        return int(r.headers.get("Content-Length", 0)), r.headers.get("Accept-Ranges", "")


def human(n):
    for u in ("B", "KB", "MB", "GB"):
        if n < 1024:
            return "%.1f %s" % (n, u)
        n /= 1024.0
    return "%.1f TB" % n


def dur(sec):
    if sec < 90:
        return "%.0fs" % sec
    if sec < 5400:
        return "%.1f min" % (sec / 60)
    return "%.1f h" % (sec / 3600)


def fetch(url, dest, expect=None):
    req = urllib.request.Request(url, method="HEAD", headers={"User-Agent": UA})
    with urllib.request.urlopen(req, timeout=60) as r:
        total = int(r.headers.get("Content-Length", 0))
        ranges = r.headers.get("Accept-Ranges", "")
    have = os.path.getsize(dest) if os.path.exists(dest) else 0
    if total and have == total:
        print("  %s already complete (%s)" % (os.path.basename(dest), human(total)), flush=True)
        return True
    if expect and total and total != expect:
        print("  WARN: server says %s, expected %s" % (human(total), human(expect)), flush=True)

    headers = {"User-Agent": UA}
    mode = "wb"
    if have and "bytes" in ranges:
        headers["Range"] = "bytes=%d-" % have
        mode = "ab"
        print("  resuming at %s of %s" % (human(have), human(total)), flush=True)
    else:
        have = 0

    t0 = time.time()
    last = 0
    with urllib.request.urlopen(urllib.request.Request(url, headers=headers), timeout=120) as r, \
            open(dest, mode) as f:
        while True:
            chunk = r.read(1 << 20)
            if not chunk:
                break
            f.write(chunk)
            have += len(chunk)
            now = time.time()
            if now - last >= 10:
                last = now
                el = now - t0
                rate = have / max(el, 1e-9)
                pct = 100.0 * have / total if total else 0
                eta = (total - have) / rate if rate > 0 and total else 0
                print("    %5.1f%%  %s / %s  %s/s  ETA %s"
                      % (pct, human(have), human(total), human(rate), dur(eta)), flush=True)
    got = os.path.getsize(dest)
    if total and got != total:
        print("  INCOMPLETE: %s of %s" % (human(got), human(total)), flush=True)
        return False
    print("  done: %s (%s) in %s" % (os.path.basename(dest), human(got), dur(time.time() - t0)), flush=True)
    return True


REFS_PER_BYTE = 250_000 / 1e9


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--lang", default="de")
    ap.add_argument("--dump", default="20261101")
    ap.add_argument("--dest", default="/tmp/slobs")
    ap.add_argument("--volume", default=None, help="e.g. 01; default all")
    ap.add_argument("--url", default=None, help="explicit directory URL")
    ap.add_argument("--list", action="store_true")
    ap.add_argument("--counts", action="store_true",
                    help="print {volume: estimated article count} from a HEAD request")
    a = ap.parse_args()

    url = a.url or dir_url(a.lang, a.dump)
    files = list_files(url)
    if a.list:
        print("%s:" % url)
        for f in files:
            print("  " + f)
        return 0
    if a.counts:
        import json

        out = {}
        for f in files:
            if not f.endswith(".slob"):
                continue
            vol = f.rsplit("-vol-", 1)[-1].split(".")[0]
            try:
                out[vol] = int(remote_size(url + f)[0] * REFS_PER_BYTE)
            except Exception as e:
                print("  %s: %s" % (f, e), file=sys.stderr)
        print(json.dumps(out))
        return 0
    if a.volume:
        files = [f for f in files if "-%s." % a.volume.zfill(2) in f]
        if not files:
            print("no file matching volume %s" % a.volume)
            return 1
    os.makedirs(a.dest, exist_ok=True)
    print("%d file(s) from %s -> %s" % (len(files), url, a.dest), flush=True)
    ok = True
    for f in files:
        ok = fetch(url + f, os.path.join(a.dest, f)) and ok
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
