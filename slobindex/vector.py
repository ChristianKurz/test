#!/usr/bin/env python3
"""Brute-force int8 vector search over the index/vec store.

4 M x 256 int8 rows are scanned in chunks straight from the .i8 files (mmap),
so RAM stays at a few tens of MB and no ANN library is needed: ~3.2 M rows scan
in well under a second on the phone's 8 cores.
"""
import os
import sqlite3

import numpy as np

HERE = os.path.dirname(os.path.abspath(__file__))
VEC_DB = os.path.join(HERE, "index", "vec.db")
VEC_DIR = os.path.join(HERE, "index", "vec")
CHUNK = 1 << 18


class VecIndex:
    def __init__(self, vec_db=VEC_DB, vec_dir=VEC_DIR, dim=256):
        self.ok = os.path.exists(vec_db)
        self.dim = dim
        self.files = {}
        if not self.ok:
            return
        # Discover shards from the directory instead of "SELECT ... GROUP BY
        # lang, vol, shard" over vec.db, which aggregated 325 MB (~7.7s) to
        # build this 6-entry map. The .i8 files are fixed-width (dim int8 per
        # row) and named "<vol>.<shard>.i8", so count = filesize / dim.
        try:
            names = sorted(os.listdir(vec_dir))
        except OSError:
            names = []
        for name in names:
            if not name.endswith(".i8"):
                continue
            stem, _, shard_s = name[:-3].rpartition(".")
            if not stem or not shard_s.isdigit():
                continue
            path = os.path.join(vec_dir, name)
            lg = stem.split("wiki", 1)[0].lower() if "wiki" in stem.lower() else None
            if lg not in ("en", "de"):
                continue
            size = os.path.getsize(path)
            if size % dim:
                continue  # torn/partial shard, skip rather than misalign rows
            self.files[(lg, stem, int(shard_s))] = (path, size // dim)
        self.con = sqlite3.connect("file:%s?mode=ro" % vec_db, uri=True)
        self.con.execute("PRAGMA cache_size=-16384")

    def langs(self):
        return sorted({k[0] for k in self.files})

    def search(self, qvec, lang=None, n=50):
        if not self.ok or not self.files:
            return []
        q = np.clip(np.round(np.asarray(qvec, dtype=np.float32) * 127.0), -127, 127).astype(np.int16)
        best = []  # (score, vol, shard, rowo)
        for (lg, vol, shard), (path, count) in self.files.items():
            if lang and lg != lang:
                continue
            mm = np.memmap(path, dtype=np.int8, mode="r", shape=(count, self.dim))
            for start in range(0, count, CHUNK):
                stop = min(start + CHUNK, count)
                block = np.asarray(mm[start:stop], dtype=np.int16)
                sc = block @ q
                k = min(n, len(sc))
                idx = np.argpartition(-sc, k - 1)[:k]
                for i in idx:
                    best.append((int(sc[i]), vol, shard, start + int(i)))
            del mm
        best.sort(reverse=True)
        best = best[:n]
        if not best:
            return []
        out = []
        for sc, vol, shard, rowo in best:
            r = self.con.execute(
                "SELECT key, vol, bin, item FROM vec WHERE lang=? AND vol=? AND shard=? AND rowo=?",
                (lang or self._lang_of(vol), vol, shard, rowo),
            ).fetchone()
            if r:
                out.append({"key": r[0], "vol": r[1], "bin": r[2], "item": r[3], "score": sc / (127.0 * 127.0)})
        return out

    def _lang_of(self, vol):
        for (lg, v, s) in self.files:
            if v == vol:
                return lg
        return None

    def lead_of(self, vol, bin, item):
        return None
