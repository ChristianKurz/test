#!/usr/bin/env python3
"""Build int8 static-embedding vectors for the local Wikipedia index.

  python3 build_vectors.py --db index/de.db --lang de --model model --shards 3

For every row of `fts` (title + lead) it stores a 256-dim int8 vector:
  index/vec.db                      rows: (lang, vol, shard, rowo, bin, item, key)
  index/vec/<vol>.<shard>.i8        raw int8 matrix, row order == rowo

Shards are independent processes; a shard can be rebuilt alone (--redo).
"""
import argparse
import os
import sqlite3
import sys
import time

import numpy as np
from m2v import Embedder

SCHEMA = """
CREATE TABLE IF NOT EXISTS meta(name TEXT PRIMARY KEY, value TEXT);
CREATE TABLE IF NOT EXISTS vec(
  lang TEXT NOT NULL, vol TEXT NOT NULL, shard INT NOT NULL, rowo INT NOT NULL,
  bin INT NOT NULL, item INT NOT NULL, key TEXT NOT NULL,
  PRIMARY KEY (lang, vol, shard, rowo));
"""


def build_shard(db_path, vec_db, model_dir, lang, vol, shard, nshards, dim, text_chars):
    out_dir = os.path.join(os.path.dirname(os.path.abspath(vec_db)), "vec")
    os.makedirs(out_dir, exist_ok=True)
    out_i8 = os.path.join(out_dir, "%s.%d.i8" % (vol, shard))
    emb = Embedder(model_dir)
    src = sqlite3.connect("file:%s?mode=ro" % db_path, uri=True)
    rows = src.execute(
        "SELECT rowid, bin, item, key, text FROM fts WHERE vol=? AND (rowid % ?) = ? ORDER BY rowid",
        (vol, nshards, shard),
    )
    out_tsv = os.path.join(out_dir, "%s.%d.tsv" % (vol, shard))

    t0 = time.time()
    n = 0
    batch_v, batch_r = [], []

    def flush():
        nonlocal batch_v, batch_r
        if not batch_v:
            return
        with open(out_i8, "ab") as f:
            f.write(np.stack(batch_v).tobytes())
        with open(out_tsv, "a", encoding="utf-8") as f:
            f.writelines("%d\t%s\t%d\t%d\t%s\n" % (r[3], r[1], r[4], r[5], r[6].replace("\t", " ")) for r in batch_r)
        batch_v, batch_r = [], []

    with open(out_i8, "wb"):
        pass
    with open(out_tsv, "w", encoding="utf-8"):
        pass
    for rowo, b, i, key, text in rows:
        body = text[:text_chars] if text else ""
        v = emb.encode(((key + " ") * 2 + "\u2014 " + body) if body else key)
        q = np.clip(np.round(v * 127.0), -127, 127).astype(np.int8)
        batch_v.append(q)
        batch_r.append((lang, vol, shard, n, b, i, key))
        n += 1
        if len(batch_v) >= 512:
            flush()
            if n % 20480 == 0:
                print("  %s shard%d %d rows %.0fs" % (vol, shard, n, time.time() - t0), flush=True)
    if batch_v:
        flush()
    print("%s shard%d: %d rows %.0fs" % (vol, shard, n, time.time() - t0), flush=True)


def merge(vec_db, lang):
    out_dir = os.path.join(os.path.dirname(os.path.abspath(vec_db)), "vec")
    con = sqlite3.connect(vec_db)
    con.executescript("PRAGMA journal_mode=WAL;PRAGMA synchronous=OFF;" + SCHEMA)
    con.execute("DELETE FROM vec WHERE lang=?", (lang,))
    con.commit()
    total = 0
    for name in sorted(os.listdir(out_dir)):
        if not name.endswith(".tsv"):
            continue
        vol, shard = name[:-4].rsplit(".", 1)
        n = 0
        with open(os.path.join(out_dir, name), encoding="utf-8") as f:
            while True:
                chunk = [line.rstrip("\n").split("\t") for line in [next(f, "") for _ in range(5000)]]
                chunk = [c for c in chunk if len(c) == 5]
                if not chunk:
                    break
                con.executemany(
                    "INSERT OR REPLACE INTO vec(lang,vol,shard,rowo,bin,item,key) VALUES(?,?,?,?,?,?,?)",
                    [(lang, vol, int(shard), int(c[0]), int(c[2]), int(c[3]), c[4]) for c in chunk],
                )
                n += len(chunk)
        con.commit()
        print("  %s: %d rows" % (name, n), flush=True)
        total += n
    con.execute("INSERT OR REPLACE INTO meta VALUES(?,?)", ("merged:" + lang, "%d rows %s" % (total, time.strftime("%F %T"))))
    con.commit()
    print("merged %d rows into %s" % (total, vec_db), flush=True)
    con.close()


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--db", required=True)
    ap.add_argument("--vec-db", default=None)
    ap.add_argument("--lang", required=True)
    ap.add_argument("--model", default=os.path.join(os.path.dirname(os.path.abspath(__file__)), "model"))
    ap.add_argument("--shards", type=int, default=1)
    ap.add_argument("--shard", type=int, default=None, help="run only this shard")
    ap.add_argument("--text-chars", type=int, default=160)
    ap.add_argument("--vol", default=None, help="volume (default: all in db)")
    ap.add_argument("--merge", action="store_true", help="only merge shard TSVs into vec.db")
    a = ap.parse_args()

    vec_db = a.vec_db or os.path.join(os.path.dirname(os.path.abspath(a.db)), "vec.db")
    if a.merge:
        merge(vec_db, a.lang)
        return
    con = sqlite3.connect("file:%s?mode=ro" % a.db, uri=True)
    if a.vol:
        vols = [a.vol]
    else:
        vols = [
            r[0]
            for r in con.execute(
                "SELECT DISTINCT vol FROM fts WHERE vol LIKE ? ORDER BY vol", (a.lang + "%",)
            )
        ]
    con.close()
    if not vols:
        sys.exit("no volumes for lang %s" % a.lang)
    print("volumes:", vols, flush=True)
    for vol in vols:
        for shard in range(a.shards):
            if a.shard is not None and shard != a.shard:
                continue
            build_shard(a.db, vec_db, a.model, a.lang, vol, shard, a.shards, 256, a.text_chars)


if __name__ == "__main__":
    main()
