"""Build the per-language disambiguation-page title set (index/cache/<lang>.sqlite).

Resumable: progress is a rowid watermark in the cache DB, so an interrupted run continues
where it stopped instead of rescanning the article table.
"""
import json
import os
import sqlite3
import sys

from ..core import INDEX_DIR, article_text
from ..hints import _cache_db


def build(lang=None, batch=200_000):
    from ..core import available_langs
    lg = lang or (available_langs() or ["de"])[0]
    con = sqlite3.connect("file:%s?mode=ro" % os.path.join(INDEX_DIR, "%s.db" % lg), uri=True)
    cache = _cache_db(lg)
    if cache is None:
        raise SystemExit("no cache dir")
    have = {r[0] for r in cache.execute("SELECT title FROM bkl")}
    done = int((cache.execute("SELECT value FROM meta WHERE key='bkl_done'").fetchone() or ["0"])[0])
    last, n = done, 0
    while True:
        rows = con.execute(
            "SELECT rowid, key, vol, bin, item FROM fts WHERE length(text) >= 899 AND rowid > ? "
            "ORDER BY rowid LIMIT ?",
            (last, batch),
        ).fetchall()
        if not rows:
            break
        caught = []
        for rowid, key, vol, bin, item in rows:
            tail = article_text(vol, bin, item, 1800)[-800:]
            if "Begriffskl\u00e4rungsseite" in tail or "Titel dieses Artikels ist mehrdeutig" in tail:
                caught.append(key)
        if caught:
            cache.executemany("INSERT OR IGNORE INTO bkl VALUES(?)", [(t,) for t in caught])
        last = rows[-1][0]
        cache.execute("INSERT OR REPLACE INTO meta VALUES('bkl_done',?)", (str(last),))
        cache.commit()
        n += len(caught)
        print("rowid %d  +%d  total %d" % (last, n, len(have) + n), file=sys.stderr, flush=True)
    cache.execute("INSERT OR REPLACE INTO meta VALUES('bkl_tail','1')")
    cache.commit()
    return {"lang": lg, "new": n, "bkl_total": len(have) + n}
