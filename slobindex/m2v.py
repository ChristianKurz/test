#!/usr/bin/env python3
"""Minimal, dependency-free Model2Vec (static embedding) runtime.

Termux has no wheels for `tokenizers`/`safetensors`, so this re-implements the
two bits we need from the HF files:
  * sentencepiece-style Unigram Viterbi over tokenizer.json's vocab+score
  * safetensors header parse + raw float32 row lookup
Embedding = mean of token vectors, L2-normalised (model2vec static model).

    from m2v import Embedder
    e = Embedder("model"); v = e.encode("Bauhaus Kunstschule")
"""
import json
import os
import unicodedata

import numpy as np

MAX_PIECE = 24
META_SPACE = "\u2581"


def _load_safetensors(path):
    with open(path, "rb") as f:
        n = int.from_bytes(f.read(8), "little")
        hdr = json.loads(f.read(n))
        base = 8 + n
        f.seek(base)
        blobs = {}
        for name, info in hdr.items():
            if name == "__metadata__":
                continue
            dtype, shape = info["dtype"], info["shape"]
            o, e = info["data_offsets"]
            f.seek(base + o)
            raw = f.read(e - o)
            if dtype == "F32":
                arr = np.frombuffer(raw, dtype="<f4")
            elif dtype == "F16":
                arr = np.frombuffer(raw, dtype="<f2").astype(np.float32)
            else:
                continue
            blobs[name] = arr.reshape(shape) if shape else arr
        return blobs, hdr.get("__metadata__") or {}


class Embedder:
    def __init__(self, model_dir, weights="mean"):
        self.dir = model_dir
        cfg = json.load(open(os.path.join(model_dir, "config.json")))
        self.dim_cfg = cfg.get("hidden_dim")
        self.normalize = bool(cfg.get("normalize", True))
        tok = json.load(open(os.path.join(model_dir, "tokenizer.json")))
        m = tok["model"]
        self.unk_id = m.get("unk_id", 1)
        vocab = m["vocab"]
        self.pieces = {}
        maxlen = 1
        for i, (p, s) in enumerate(vocab):
            self.pieces[p] = (i, s)
            if len(p) > maxlen:
                maxlen = len(p)
        self.maxlen = min(maxlen, MAX_PIECE)
        self.unk_score = self.pieces.get("<unk>", (0, -20.0))[1]
        if "[UNK]" in self.pieces:
            self.unk_id = self.pieces["[UNK]"][0]
            self.unk_score = self.pieces["[UNK]"][1]
        blobs, meta = _load_safetensors(os.path.join(model_dir, "model.safetensors"))
        emb = None
        for k in ("embeddings", "embedding", "model.embeddings", "static.embeddings"):
            if k in blobs:
                emb = blobs[k]
                break
        if emb is None:
            emb = max(blobs.values(), key=lambda a: a.size)
        self.emb = np.ascontiguousarray(emb.astype(np.float32))
        self.dim = self.emb.shape[1]
        self.weights_mode = weights
        self.meta = meta

    # ---- tokenisation -----------------------------------------------------
    @staticmethod
    def _normalize(s):
        s = s.replace("\u2581", " ")
        s = unicodedata.normalize("NFKC", s)
        s = "".join(c for c in s if c.isprintable() or c == " ")
        return " ".join(s.split())

    def tokenize(self, text):
        s = self._normalize(text)
        if not s:
            return []
        s = META_SPACE + s.replace(" ", META_SPACE)
        pieces = self.pieces
        maxlen = self.maxlen
        n = len(s)
        best = [float("-inf")] * (n + 1)
        back = [0] * (n + 1)
        ids = [self.unk_id] * (n + 1)
        best[0] = 0.0
        for i in range(n):
            cur = best[i]
            if cur == float("-inf"):
                continue
            for ln in range(1, min(maxlen, n - i) + 1):
                p = s[i : i + ln]
                hit = pieces.get(p)
                if hit is None:
                    continue
                sc = cur + hit[1]
                j = i + ln
                if sc > best[j]:
                    best[j] = sc
                    back[j] = i
                    ids[j] = hit[0]
            # unknown fallback: one character
            sc = cur + self.unk_score
            if sc > best[i + 1]:
                best[i + 1] = sc
                back[i + 1] = i
                ids[i + 1] = self.unk_id
        out = []
        j = n
        while j > 0:
            out.append(ids[j])
            j = back[j]
        out.reverse()
        return out

    # ---- embedding --------------------------------------------------------
    def encode(self, text):
        ids = self.tokenize(text)
        if not ids:
            return np.zeros(self.dim, dtype=np.float32)
        v = self.emb[np.asarray(ids)].mean(axis=0)
        if self.normalize:
            nrm = float(np.linalg.norm(v))
            if nrm > 0:
                v /= nrm
        return v.astype(np.float32)

    def encode_batch(self, texts):
        out = np.zeros((len(texts), self.dim), dtype=np.float32)
        for i, t in enumerate(texts):
            out[i] = self.encode(t)
        return out


if __name__ == "__main__":
    import sys
    import time

    d = sys.argv[1] if len(sys.argv) > 1 else os.path.join(os.path.dirname(__file__), "model")
    e = Embedder(d)
    print("dim", e.dim, "vocab", len(e.pieces), "maxlen", e.maxlen, "meta", e.meta)
    tests = ["Bauhaus Kunstschule Weimar", "Dampfmaschine von James Watt", "Paris", "France", "Banana"]
    t0 = time.time()
    vecs = {t: e.encode(t) for t in tests}
    dt = time.time() - t0
    print("encode %.1f ms/text" % (dt / len(tests) * 1000))
    print("tokens:", tests[0], "->", e.tokenize(tests[0])[:12])
    for a in tests:
        for b in tests:
            if a < b:
                print("  %.3f  %s | %s" % (float(vecs[a] @ vecs[b]), a, b))
