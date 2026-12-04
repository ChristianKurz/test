#!/usr/bin/env python3
"""Build a local SQLite (FTS5) search index over SLOB wikipedia volumes.

  python3 build_index.py --db index/de.db --lang de --jobs 6 /sdcard/wikipedia/dewiki20261101-vol-01.slob ...

DB layout (one DB per language):
  meta(name,value)              -- lang:<vol>, complete:<vol>, built:<vol>
  refs(norm,key,vol,bin,item)   -- every title + alias (built by the main process)
  art(key,vol,bin,item,snippet) -- shadow table: 1500-char readable lead (snippets, hints)
  fts(key,vol,bin,item,text)    -- contentless FTS5: terms only, no stored text

Each worker writes its own scratch DB (no writer contention, no giant WAL);
the main process merges them at the end. Resumable per volume.
"""
import argparse
import html
import multiprocessing as mp
import os
import re
import sqlite3
import time
import unicodedata

from .. import slobread

SCHEMA = """
CREATE TABLE IF NOT EXISTS meta(name TEXT PRIMARY KEY, value TEXT);
CREATE TABLE IF NOT EXISTS refs(
  norm TEXT NOT NULL, key TEXT NOT NULL, vol TEXT NOT NULL,
  bin INTEGER NOT NULL, item INTEGER NOT NULL);
CREATE INDEX IF NOT EXISTS refs_norm ON refs(norm);
CREATE INDEX IF NOT EXISTS refs_bin_item ON refs(vol, bin, item);
CREATE TABLE IF NOT EXISTS art(key TEXT PRIMARY KEY, vol TEXT, bin INT, item INT, snippet TEXT);
CREATE VIRTUAL TABLE IF NOT EXISTS fts USING fts5(
  key, vol, bin, item, text,
  content='',                 -- contentless: FTS5 keeps the index, not the text
  tokenize="unicode61 remove_diacritics 2");
"""

SCHEMA_VERSION = "2-shadow"

_TAG = re.compile(r"<[^>]*>")
_SCRIPT = re.compile(r"<(script|style)\b.*?</\1>", re.S | re.I)
_HDR = re.compile(r"<details id=\"a2-article-header\".*?</details>", re.S | re.I)
_BR = re.compile(r"<br\s*/?>", re.I)
_BLOCK = re.compile(r"</(p|div|li|h[1-6]|tr|table|dd|dt)>", re.I)
_WS = re.compile(r"[ \t\r\f\v]+")
_NL = re.compile(r"\n{3,}")
_REFMARK = re.compile(r"\[\s*\d+\s*\]")


def fold(s):
    s = unicodedata.normalize("NFKD", s)
    s = "".join(c for c in s if not unicodedata.combining(c))
    return " ".join(s.casefold().split())


def html_to_text(markup, limit=900):
    m = _HDR.sub(" ", markup, count=1)
    m = _SCRIPT.sub(" ", m)
    m = _BR.sub("\n", m)
    m = _BLOCK.sub("\n", m)
    m = _TAG.sub(" ", m)
    t = html.unescape(m).replace("\xa0", " ")
    t = _WS.sub(" ", t)
    t = _NL.sub("\n\n", t).strip()
    t = _REFMARK.sub("", t)
    return t[:limit]


# ---------------------------------------------------------------- worker side
W = {}


def _init(slob_path, src_db, scratch_dir, vol, limit):
    W.update(
        slob=slobread.Slob(slob_path),
        src=sqlite3.connect("file:%s?mode=ro" % src_db, uri=True, check_same_thread=False),
        scratch=scratch_dir,
        vol=vol,
        limit=limit,
        out=None,
        n=0,
    )
    W["src"].execute("PRAGMA cache_size=-8192")


def _out_db():
    if W["out"] is None:
        wid = mp.current_process()._identity[0] if mp.current_process()._identity else 0
        p = os.path.join(W["scratch"], "%s.w%d.db" % (W["vol"], wid))
        con = sqlite3.connect(p)
        con.executescript(
            "PRAGMA journal_mode=OFF;PRAGMA synchronous=OFF;"
            "PRAGMA cache_size=-32768;PRAGMA temp_store=MEMORY;"
            "CREATE TABLE IF NOT EXISTS art(key TEXT PRIMARY KEY, vol TEXT, bin INT, item INT, snippet TEXT);"
            "CREATE TABLE IF NOT EXISTS stage(key TEXT, vol TEXT, bin INT, item INT, text TEXT);"
        )
        W["out"] = con
    return W["out"]


def _flush(con, rows):
    """Write one batch: readable text into `art`, terms into the contentless `fts`."""
    con.executemany("INSERT OR REPLACE INTO art VALUES(?,?,?,?,?)", [(k, v, b, i, t) for k, v, b, i, t in rows])
    con.executemany("INSERT INTO stage(key,vol,bin,item,text) VALUES(?,?,?,?,?)", rows)


def _task(args):
    lo, hi = args
    src = W["src"]
    slob = W["slob"]
    rows = src.execute(
        "SELECT bin,item,key FROM refs WHERE vol=? AND bin>=? AND bin<? ORDER BY bin,item",
        (W["vol"], lo, hi),
    ).fetchall()
    if not rows:
        return 0
    grp = {}
    for b, item, key in rows:
        grp.setdefault(b, {}).setdefault(item, []).append(key)
    del rows
    con = _out_db()
    out = []
    for b, items in grp.items():
        bins = slob.get_bin(b)["items"]
        for item, keys in items.items():
            raw = bins[item] if item < len(bins) else b""
            if not raw:
                continue
            text = html_to_text(raw.decode(slob.encoding, "replace"), W["limit"])
            if text:
                out.append((keys[0], W["vol"], b, item, text))
        if len(out) >= 2000:
            _flush(con, out)
            W["n"] += len(out)
            out = []
    if out:
        _flush(con, out)
        W["n"] += len(out)
    con.commit()
    return 0


# ------------------------------------------------------------------ main side
def build(db_path, slob_path, lang, limit, jobs, verbose=True):
    slob_path = os.path.abspath(slob_path)
    vol = os.path.basename(slob_path).replace(".slob", "")
    con = sqlite3.connect(db_path)
    con.executescript(
        "PRAGMA journal_mode=WAL;PRAGMA synchronous=OFF;PRAGMA cache_size=-32768;" + SCHEMA
    )
    if con.execute("SELECT 1 FROM meta WHERE name=?", ("complete:" + vol,)).fetchone():
        print("already complete:", vol)
        con.close()
        return
    con.execute("INSERT OR REPLACE INTO meta VALUES(?,?)", ("lang:" + vol, lang))
    con.execute("INSERT OR REPLACE INTO meta VALUES(?,?)", ("schema", SCHEMA_VERSION))
    con.commit()

    slob = slobread.Slob(slob_path)
    t0 = time.time()
    batch, nrefs = [], 0
    for key, b, i, frag in slob.iter_refs():
        if key.startswith("~/"):  # bundled assets (css/js/fonts), not articles
            continue
        batch.append((fold(key + ("#" + frag if frag else "")), key, vol, b, i))
        nrefs += 1
        if len(batch) >= 20000:
            con.executemany("INSERT INTO refs VALUES(?,?,?,?,?)", batch)
            batch.clear()
    if batch:
        con.executemany("INSERT INTO refs VALUES(?,?,?,?,?)", batch)
    con.commit()
    con.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    print("refs %d in %.0fs" % (nrefs, time.time() - t0), flush=True)
    nbin = slob.store_count
    slob.close()

    scratch = os.path.join(os.path.dirname(os.path.abspath(db_path)), "scratch")
    os.makedirs(scratch, exist_ok=True)
    t1 = time.time()
    step = 60
    tasks = [(lo, min(lo + step, nbin)) for lo in range(0, nbin, step)]
    pool = mp.Pool(
        jobs,
        _init,
        (slob_path, os.path.abspath(db_path), scratch, vol, limit),
        maxtasksperchild=200,
    )
    ntask = 0
    try:
        it = pool.imap_unordered(_task, tasks, chunksize=1)
        while True:
            try:
                it.next(timeout=300)
            except StopIteration:
                break
            except mp.TimeoutError:
                raise RuntimeError("no progress for 300s — worker died? aborting") from None
            ntask += 1
            if verbose and ntask % 50 == 0:
                print("  tasks %d/%d  %.0fs" % (ntask, len(tasks), time.time() - t1), flush=True)
    finally:
        pool.terminate()
        pool.join()

    wdbs = sorted(
        os.path.join(scratch, n) for n in os.listdir(scratch) if n.startswith(vol + ".w") and n.endswith(".db")
    )
    for p in wdbs:
        con.execute("ATTACH DATABASE ? AS w", (p,))
        con.execute("INSERT OR REPLACE INTO art(key,vol,bin,item,snippet) SELECT key,vol,bin,item,snippet FROM w.art")
        con.execute("INSERT INTO fts(key,vol,bin,item,text) SELECT key,vol,bin,item,text FROM w.stage")
        con.commit()
        con.execute("DETACH DATABASE w")
        for suf in ("", "-wal", "-shm"):
            try:
                os.unlink(p + suf)
            except OSError:
                pass
    nart = con.execute("SELECT count(*) FROM fts WHERE vol=?", (vol,)).fetchone()[0]
    con.execute("INSERT OR REPLACE INTO meta VALUES(?,?)", ("complete:" + vol, str(nart)))
    con.execute("INSERT OR REPLACE INTO meta VALUES(?,?)", ("built:" + vol, time.strftime("%F %T")))
    con.commit()
    try:
        con.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    except sqlite3.OperationalError:
        pass
    print("volume %s: %d articles in %.0fs" % (vol, nart, time.time() - t1), flush=True)
    con.close()


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--db", required=True)
    ap.add_argument("--lang", required=True)
    ap.add_argument("--jobs", type=int, default=1)
    ap.add_argument("--lead", type=int, default=1500)
    ap.add_argument("slob", nargs="+")
    a = ap.parse_args()
    os.makedirs(os.path.dirname(os.path.abspath(a.db)), exist_ok=True)
    for p in a.slob:
        build(a.db, p, a.lang, a.lead, a.jobs)


if __name__ == "__main__":
    main()
