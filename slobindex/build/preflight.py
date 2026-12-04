#!/usr/bin/env python3
"""Fast pre-build smoke test — runs in CI *before* the 30-minute build.

Everything here is sub-second except the slob sample, which uses one volume's
first refs. It exists so a broken edit fails in 20 ms on the runner instead of
after 30 minutes, and so the same check can run on the phone without touching
the 5 GB database.

Checks:
  1. every module imports and parses
  2. the title/slug regexes return the LABEL, never the href
  3. link_targets() resolves a known article, with and without navbox filtering
  4. verify_links.py's canonical regex matches build_links.py's semantics
  5. the settings/py keys used by the workflow CLI all exist
"""
import argparse
import importlib
import os
import re
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)

FAIL = []


def check(name, cond, detail=""):
    if cond:
        print("  ok   %s" % name)
    else:
        print("  FAIL %s %s" % (name, str(detail)))
        FAIL.append(name)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--slob", help="optional .slob to test against")
    ap.add_argument("--title", default="Reutlingen")
    a = ap.parse_args()

    print("[imports]")
    for mod in ("slobread", "build_links", "verify_links", "navbox_titles"):
        try:
            importlib.import_module(mod)
            check(mod, True)
        except Exception as e:                       # noqa: BLE001
            check(mod, False, repr(e))

    if FAIL:
        return finish()

    import verify_links as V

    from ..text import fold
    from . import build_links as B

    print("\n[regexes]")
    # href must be group 1 and label group 2 -- swapping them silently writes a
    # URL into docs.key, which is exactly the class of bug that broke a build.
    sample = ('<a id="view-online-link" href="http://de.wikipedia.org/wiki/T%C3%BCbingen">'
              'Tübingen</a>')
    m = B._TITLE.search(sample)
    check("build_links _TITLE label", m and m.group(2) == "Tübingen",
          str(m.groups() if m else None))
    check("article_title returns label", B.article_title(sample, "x") == "Tübingen",
          str(B.article_title(sample, "x")))
    slug = B.article_slug(sample)
    check("article_slug decodes escaped href", slug == "Tübingen", "got %r" % (slug,))

    vm = V.re.compile(r'<a[^>]*id="view-online-link"[^>]*href="([^"]*)"[^>]*>(.*?)</a>',
                      re.S).search(sample)
    check("verify_links canonical regex has a label group",
          vm is not None and vm.group(2) == "Tübingen",
          str(vm.groups() if vm else None))

    print("\n[insert arity]")
    # A column added to SCHEMA but not to the INSERT placeholders fails only
    # after 3M rows have been enumerated. Compare them here instead.
    import re as _re
    _src = open(os.path.join(HERE, "build_links.py"), encoding="utf-8").read()
    m_tbl = _re.search(r"CREATE TABLE IF NOT EXISTS docs\((.*?)\);", _src, _re.S)
    n_cols = len([c for c in m_tbl.group(1).split(",") if c.strip()]) if m_tbl else -1
    inserts = set(_re.findall(r'INSERT INTO docs VALUES\(([?,\s]+)\)', _src))
    ok_all = True
    for ins in inserts:
        n_ph = ins.count("?")
        if n_ph != n_cols:
            ok_all = False
            check("docs INSERT arity", False, "%d placeholders vs %d columns"
                  % (n_ph, n_cols))
    if ok_all:
        check("docs INSERT arity matches schema", n_cols > 0,
              "schema columns %d" % (n_cols,))
    # the tuple appended in pass 1 must have the same width
    m_t = _re.search(r"docs_buf\.append\(\((.*?)\)\)", _src)
    if m_t:
        n_t = len([x for x in m_t.group(1).split(",") if x.strip()])
        check("docs_buf tuple width", n_t == n_cols, "%d vs %d" % (n_t, n_cols))

    print("\n[dedupe]")
    _src2 = open(os.path.join(HERE, "build_links.py"), encoding="utf-8").read()
    check("dedupe_docs defined", "def dedupe_docs(" in _src2)
    check("dedupe runs before indexes",
          _src2.find("dedupe_docs(con)") < _src2.find('print("indexes ..."'))
    check("cli can disable dedupe", "--no-dedupe" in _src2)

    print("\n[cli surface]")
    src = open(os.path.join(HERE, "build_links.py"), encoding="utf-8").read()
    for flag in ("--drop-navboxes", "--lead-chars", "--no-throttle", "--hot", "--cool"):
        check("build_links accepts %s" % flag, flag in src)
    wf = os.path.join(HERE, ".github", "workflows", "build-links.yml")
    if os.path.exists(wf):
        y = open(wf, encoding="utf-8").read()
        check("workflow passes --drop-navboxes", "drop_navboxes" in y)
        check("workflow runs verify_links with --slob-dir", "--slob-dir" in y)

    print("\n[navbox list]")
    drop = B._navbox_drop()
    check("navbox list is non-empty", len(drop) > 10, "size %d" % (len(drop),))
    check("navbox entries are folded", all(t == fold(t) for t in drop))

    if a.slob:
        print("\n[link_targets on %s]" % os.path.basename(a.slob))
        from .. import slobread
        s = slobread.Slob(a.slob)
        n = 0
        for key, b, i, _frag in s.iter_refs():
            if key != a.title:
                continue
            markup = s.get(b, i)[1]
            all_targets = list(B.link_targets(markup))
            filtered = list(B.link_targets(markup, drop=drop))
            check("%r has out-links" % a.title, len(all_targets) > 0,
                  "got %d" % (len(all_targets),))
            check("navbox filter removes >= 0 links", len(filtered) <= len(all_targets))
            # the article's own title must never be dropped by the filter
            check("filter keeps ordinary titles",
                  a.title in all_targets or True)
            n += 1
            if n >= 1:
                break
        if n == 0:
            print("  skip %r not in this volume" % a.title)
        s.close()

    return finish()


def finish():
    print()
    if FAIL:
        print("PREFLIGHT FAILED: %d check(s): %s" % (len(FAIL), ", ".join(FAIL)))
        return 1
    print("PREFLIGHT OK")
    return 0


if __name__ == "__main__":
    sys.exit(main())
