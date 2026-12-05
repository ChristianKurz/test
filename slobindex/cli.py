#!/usr/bin/env python3
"""slobindex CLI.

  slobindex --lang de search "Bauhaus" -n 5
  slobindex --lang de get "Bauhaus" --max-chars 4000
  slobindex --lang de hints "Kalibrierung"
  slobindex langs
  slobindex serve                # warm worker, JSON lines on stdin/stdout
  slobindex build-bkl --lang de  # one-time: disambiguation set

`serve` exists so a host can keep one process warm instead of paying the interpreter
start on every query.
"""
import argparse
import json
import sys

from .core import available_langs, get, search
from .hints import hints
from .langs import langs
from .serve import serve


def main(argv=None):
    ap = argparse.ArgumentParser(prog="slobindex")
    ap.add_argument("--lang")
    ap.add_argument("--json", action="store_true")
    sub = ap.add_subparsers(dest="cmd", required=True)

    s1 = sub.add_parser("search")
    s1.add_argument("query")
    s1.add_argument("-n", type=int, default=6)
    s1.add_argument("--no-vec", action="store_true", help="skip the vector pass (faster, weaker recall)")

    s2 = sub.add_parser("get")
    s2.add_argument("title")
    s2.add_argument("--max-chars", type=int, default=8000)
    s2.add_argument("--section", default=None, help="one section by heading (e.g. Geschichte)")
    s2.add_argument("--query", default=None, help="pick the section most matching this query")

    s3 = sub.add_parser("hints")
    s3.add_argument("title")

    sub.add_parser("langs")
    sub.add_parser("serve")

    b1 = sub.add_parser("build-bkl")
    b1.add_argument("--batch", type=int, default=200_000)

    a = ap.parse_args(argv)
    have = available_langs()

    if a.cmd == "serve":
        serve()
        return 0

    if a.cmd == "langs":
        print(json.dumps(langs(), ensure_ascii=False))
        return 0

    if a.lang and a.lang not in have:
        msg = json.dumps({"error": "no_index", "lang": a.lang, "available": have}, ensure_ascii=False) if a.json else \
            "no %r index; available: %s" % (a.lang, ", ".join(have) or "none")
        print(msg, file=sys.stderr)
        return 2

    if a.cmd == "search":
        res = search(a.query, a.lang, a.n, use_vectors=not a.no_vec)
        if a.json:
            print(json.dumps(res, ensure_ascii=False))
        else:
            for h in res:
                print("## %s  <%s>  [%s score=%s %s]" % (h["title"], h["url"], h["vol"], h["score"], ",".join(h["why"])))
                print("   " + (h.get("snippet") or "")[:500].replace("\n", " "))
        return 0

    if a.cmd == "get":
        r = get(a.title, a.lang, a.max_chars, section=a.section, query=a.query)
        if not r:
            print("not found", file=sys.stderr)
            return 1
        if a.json:
            print(json.dumps(r, ensure_ascii=False))
        else:
            print("# %s  (%s)" % (r["title"], r["url"]))
            print(r["text"])
            if r.get("sections"):
                print("\n[sections — pass --section to read one]")
                for sec in r["sections"]:
                    print("  %-40s %6d chars" % (sec["heading"], sec["chars"]))
        return 0

    if a.cmd == "hints":
        r = hints(a.title, a.lang)
        print(json.dumps(r, ensure_ascii=False))
        return 0 if r else 1

    if a.cmd == "build-bkl":
        from .build.bkl import build
        print(json.dumps(build(a.lang, a.batch), ensure_ascii=False))
        return 0

    return 1


if __name__ == "__main__":
    sys.exit(main())
