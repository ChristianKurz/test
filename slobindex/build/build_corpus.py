"""Build one SQLite file per language, in one pass over the .slob.

One row per article carries everything the runtime needs:

  articles  key, slug, lang, vol, bin, item, md BLOB    the only copy of the text (zstd)
  fts       contentless FTS5, terms only               search, no stored values
  refs      title -> (vol, bin, item)                  lookup
  docs      id, key, norm, vol, bin, item, lat, lon    link-graph nodes
  edges     src, dst                                   wikilinks
  aliases   norm, doc, key                             redirects / surface forms

Workers convert CHUNK_SIZE-article slices of the deduped refs table in parallel, each
into its own scratch db; ids and edges are resolved by the parent, which merges them in.
See slobindex/schema.py for the table definitions.
"""

from __future__ import annotations

import os
import sqlite3
import sys
import time

import zstandard as zstd

from .. import slobread
from ..schema import ARTICLES, ARTICLES_SEL, DOCS, FTS_WITH_ROWID
from ..text import fold
from . import links
from . import markup as bm

SCHEMA = """
CREATE TABLE IF NOT EXISTS meta(name TEXT PRIMARY KEY, value TEXT);

-- one row per article: the only copy of the text
CREATE TABLE IF NOT EXISTS articles(
  key  TEXT PRIMARY KEY,
  slug TEXT,
  lang TEXT,
  vol  TEXT NOT NULL,
  bin  INTEGER NOT NULL,
  item INTEGER NOT NULL,
  md   BLOB NOT NULL,          -- zstd(markdown, dict)
  html_bytes INTEGER,
  md_bytes   INTEGER
);
CREATE INDEX IF NOT EXISTS articles_slug ON articles(slug);

-- lookup by normalised title
CREATE TABLE IF NOT EXISTS refs(
  norm TEXT NOT NULL, key TEXT NOT NULL, vol TEXT NOT NULL,
  bin INTEGER, item INTEGER
);
CREATE INDEX IF NOT EXISTS refs_norm ON refs(norm);

-- search: terms only, no stored text (content='')
CREATE VIRTUAL TABLE IF NOT EXISTS fts USING fts5(
  key, vol, bin, item, text,
  content='',
  tokenize="unicode61 remove_diacritics 2");

-- link graph
CREATE TABLE IF NOT EXISTS docs(
  id INTEGER PRIMARY KEY, key TEXT, norm TEXT, vol TEXT,
  bin INTEGER, item INTEGER, lat REAL, lon REAL, slug TEXT
);
CREATE UNIQUE INDEX IF NOT EXISTS docs_key ON docs(key);
CREATE INDEX IF NOT EXISTS docs_norm ON docs(norm);
CREATE TABLE IF NOT EXISTS edges(src INTEGER, dst INTEGER);
CREATE TABLE IF NOT EXISTS aliases(norm TEXT, doc INTEGER, key TEXT);

CREATE TABLE IF NOT EXISTS dict(name TEXT PRIMARY KEY, lang TEXT, data BLOB);

-- Plain text of every article, indexed by fts at build time and kept so a merge can
-- re-insert terms: FTS5 with content='' stores no values, and SQL cannot decompress
-- the md blob. `slobindex.build.finish` drops this table after the final merge.
CREATE TABLE IF NOT EXISTS fts_stage(rowid INTEGER PRIMARY KEY, key TEXT, vol TEXT,
  bin INTEGER, item INTEGER, text TEXT);
"""


def _snippet_for_fts(markdown, limit=1500):
    """The text FTS5 indexes. Kept short: terms beyond the lead add nothing."""
    return markdown[:limit]


# Articles per worker task. 200 averages out the 8 KB..567 KB spread while staying
# small enough that a 4-worker pool never waits on one long task.
CHUNK_SIZE = 200
# Progress cadence: frequent enough to catch a stall early (a chunk takes ~10 s), cheap
# enough not to flood the CI log over a multi-hour job.
REPORT_EVERY = 60.0


def _is_android():
    """multiprocessing workers die with SIGSYS under Android's seccomp filter."""
    return "android" in sys.platform or os.environ.get("ANDROID_ROOT") is not None


# One process per worker, each converting a slice of bins into its own scratch DB;
# the main process merges them. A bin is 6..58 articles (mean 28) and costs ~2 s of
# conversion, so bins are the natural work unit and chunksize must stay at 1.
W = {}


def _init_worker(slob_path, scratch, vol, lang, dict_bytes, limit):
    W.clear()
    _TITLES.clear()
    W.update(
        slob=slobread.Slob(slob_path),
        scratch=scratch,
        vol=vol,
        lang=lang,
        limit=limit,
        out=None,
        n=0,
        titles=None,
        cctx=zstd.ZstdCompressor(level=bm.ZSTD_LEVEL,
                                 dict_data=zstd.ZstdCompressionDict(dict_bytes))
        if dict_bytes else zstd.ZstdCompressor(level=bm.ZSTD_LEVEL),
    )


# (bin, item) -> title for the volume the current worker holds. Cleared in _init_worker:
# keying it by (bin, item) alone would collide between volumes in one process.
_TITLES = {}


def ref_titles():
    """(bin, item) -> the title the slob's own refs table gives for that article."""
    if not _TITLES:
        for key, b, i, frag in W["slob"].iter_refs():
            if not frag:
                _TITLES.setdefault((b, i), key)
    return _TITLES


def _worker_db():
    if W["out"] is None:
        import multiprocessing as mp

        wid = mp.current_process()._identity[0] if mp.current_process()._identity else 0
        path = os.path.join(W["scratch"], "%s.w%d.db" % (W["vol"], wid))
        con = sqlite3.connect(path)
        con.executescript(
            "PRAGMA journal_mode=OFF;PRAGMA synchronous=OFF;PRAGMA cache_size=-65536;"
            "CREATE TABLE IF NOT EXISTS articles(key TEXT PRIMARY KEY, slug TEXT, lang TEXT,"
            " vol TEXT, bin INT, item INT, md BLOB, html_bytes INT, md_bytes INT);"
            "CREATE TABLE IF NOT EXISTS docs(key TEXT PRIMARY KEY, norm TEXT, vol TEXT,"
            " bin INT, item INT, lat REAL, lon REAL, slug TEXT);"
            "CREATE TABLE IF NOT EXISTS stage(key TEXT PRIMARY KEY, vol TEXT, bin INT,"
            " item INT, text TEXT);"
            "CREATE TABLE IF NOT EXISTS edges(src TEXT, dst TEXT);"
            "CREATE TABLE IF NOT EXISTS aliases(norm TEXT, key TEXT, src_key TEXT);"
        )
        W["out"] = con
    return W["out"]


def _convert_chunk(chunk):
    """Convert one fixed-size slice of refs: [(title, bin, item), ...].

    A task is a *count of articles*, not a bin: bins hold 6..58 articles, so bin-sized
    tasks made the pool ragged. Article size varies 8 KB..567 KB, but 200 articles
    average that out, which is what makes fixed-count chunks good enough here — no
    broker is needed, `imap_unordered` already hands the next chunk to a free worker.

    Everything is keyed by title in the worker: doc ids are assigned by the parent,
    the only place that can know them.
    """
    import re as _re

    slob = W["slob"]
    con = _worker_db()
    batch = {"articles": [], "docs": [], "stage": [], "edges": [], "aliases": []}

    def flush():
        for t, rows in batch.items():
            if rows:
                con.executemany(
                    "INSERT OR REPLACE INTO %s VALUES(%s)" % (t, ",".join("?" * len(rows[0]))),
                    rows)
        for t in batch:
            batch[t] = []

    for key, bin_index, item in chunk:
        if W["limit"] and W["n"] >= W["limit"]:
            break
        try:
            ctype, markup = slob.get(bin_index, item)
        except Exception:
            continue
        if not markup or "html" not in (ctype or "html"):
            continue
        header_title = bm.markup_key(markup)
        if not key or key.startswith("~/"):
            continue
        try:
            md = bm.html_to_markdown(markup)
        except Exception:
            continue
        if not md:
            continue
        loc = links.article_location(markup)
        lat, lon = loc if loc else (None, None)
        slug = bm.slug_of(bm._bs(markup[:4000]), key)
        batch["articles"].append((key, slug, W["lang"], W["vol"], bin_index, item,
                                  W["cctx"].compress(md.encode()), len(markup.encode()),
                                  len(md.encode())))
        batch["docs"].append((key, fold(key), W["vol"], bin_index, item, lat, lon, slug))
        batch["stage"].append((key, W["vol"], bin_index, item, md[:1500]))
        for t in links.link_targets(markup):
            if t != key:
                batch["edges"].append((key, t))
        header = _re.sub(r"\s+", " ", header_title or key)
        if header != key:
            batch["aliases"].append((fold(header), header, key))
        W["n"] += 1
        if len(batch["articles"]) >= 200:
            flush()
    flush()
    con.commit()
    return W["n"]


def load_popularity(path):
    """Read a pageviews file (title<TAB>count) into {title: int}."""
    out = {}
    with open(path, encoding="utf-8") as f:
        for line in f:
            line = line.rstrip("\n")
            if not line or line.startswith("#"):
                continue
            parts = line.rsplit("\t", 1)
            if len(parts) != 2:
                continue
            try:
                out[parts[0]] = int(parts[1])
            except ValueError:
                continue
    return out


def ref_chunks(slob_path, chunk_size=CHUNK_SIZE, popularity=None):
    """[(title, bin, item)] deduped by title, sliced into fixed-count chunks.

    Deduping here is what stops Aard2's historical revisions (12.9 % of vol-03's refs)
    from reaching a worker at all: the dict is built from the cheap refs table, before
    any page is read.

    `popularity` maps title -> pageviews (or any higher-is-more-used number). When
    given, refs are sorted most-popular first, so chunk 0 holds the long tail of real
    use and a user who downloads only the first few chunks keeps ~90 % of queries
    locality. Titles not in the map sort last, stably, so a missing map is deterministic.
    """
    slob = slobread.Slob(slob_path)
    seen = {}
    try:
        for key, b, i, frag in slob.iter_refs():
            if frag or key.startswith("~/"):
                continue
            seen.setdefault(key, (b, i))
    finally:
        slob.close()
    refs = [(k, b, i) for k, (b, i) in seen.items()]
    if popularity:
        # Most-requested first; unknown titles sink to the tail in stable title order.
        refs.sort(key=lambda r: popularity.get(r[0], -1), reverse=True)
    return [refs[i:i + chunk_size] for i in range(0, len(refs), chunk_size)], len(refs)


def build(db_path, slob_paths, lang, jobs=0, limit=None, verbose=True,
          chunk_size=CHUNK_SIZE, shard=None, popularity=None):
    """One pass over every volume: articles, refs, fts and the link graph."""
    con = sqlite3.connect(db_path)
    con.executescript("PRAGMA journal_mode=WAL;PRAGMA synchronous=OFF;" + SCHEMA)
    con.execute("INSERT OR REPLACE INTO meta VALUES(?,?)", ("format", "unified-1"))
    con.commit()

    t0 = time.time()

    # ---- dictionary: trained once per language, from the first volume ----
    dic = _load_dict(con, lang)
    if dic is None:
        samples = []
        first = slobread.Slob(slob_paths[0])
        for _key, b, i, frag in first.iter_refs():
            if frag:
                continue
            try:
                md = bm.html_to_markdown(first.get(b, i)[1])
            except Exception:
                continue
            if md:
                samples.append(md.encode())
            if len(samples) >= bm.DICT_TRAIN_SAMPLE:
                break
        first.close()
        dic = bm.train_dict(samples)
        if dic is not None:
            con.execute("INSERT OR REPLACE INTO dict VALUES(?,?,?)",
                        ("wiki:%s" % lang, lang, dic.as_bytes()))
            con.commit()
        if verbose:
            print("dictionary: %d bytes (%.0fs)"
                  % (len(dic.as_bytes()) if dic else 0, time.time() - t0), flush=True)
    cctx = zstd.ZstdCompressor(level=bm.ZSTD_LEVEL, dict_data=dic) if dic else \
        zstd.ZstdCompressor(level=bm.ZSTD_LEVEL)

    next_id = 1
    scratch = os.path.join(os.path.dirname(os.path.abspath(db_path)), "scratch_corpus")
    for path in slob_paths:
        next_id = _build_volume(con, cctx, path, lang, next_id, limit, verbose, scratch,
                                jobs, chunk_size, shard, popularity)

    con.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    n, hb, mb, zb = con.execute(
        "SELECT count(*), coalesce(sum(html_bytes),0), coalesce(sum(md_bytes),0),"
        " coalesce(sum(length(md)),0) FROM articles").fetchone()
    ne = con.execute("SELECT count(*) FROM edges").fetchone()[0]
    nd = con.execute("SELECT count(*) FROM docs").fetchone()[0]
    con.commit()
    con.close()
    if verbose:
        print("unified %s: %d articles, %d docs, %d edges, %.1f MB html -> %.1f MB zstd"
              % (lang, n, nd, ne, hb / 1e6, zb / 1e6), flush=True)
    return {"articles": n, "docs": nd, "edges": ne, "zst_bytes": zb}


def _load_dict(con, lang):
    row = con.execute("SELECT data FROM dict WHERE lang=? LIMIT 1", (lang,)).fetchone()
    return zstd.ZstdCompressionDict(row[0]) if row else None


def _build_volume(con, cctx, slob_path, lang, next_id, limit, verbose, scratch,
                  jobs=0, chunk_size=CHUNK_SIZE, shard=None, popularity=None):
    vol = os.path.basename(slob_path).replace(".slob", "")
    if con.execute("SELECT 1 FROM meta WHERE name=?", ("complete:" + vol,)).fetchone():
        if verbose:
            print("already complete:", vol, flush=True)
        return next_id

    t0 = time.time()
    os.makedirs(scratch, exist_ok=True)

    chunks, n_refs = ref_chunks(slob_path, chunk_size, popularity)
    if shard:
        i, n = shard
        chunks = chunks[i::n]
    if verbose:
        print("  %s: %d distinct articles in %d chunks%s"
              % (vol, n_refs, len(chunks),
                 " (shard %d/%d)" % (shard[0] + 1, shard[1]) if shard else ""), flush=True)
    if not jobs:
        jobs = 1 if _is_android() else max(1, (os.cpu_count() or 2))

    n = 0
    if jobs > 1:
        import multiprocessing as mp

        dict_bytes = None
        row = con.execute("SELECT data FROM dict WHERE lang=? LIMIT 1", (lang,)).fetchone()
        if row:
            dict_bytes = row[0]
        pool = mp.Pool(jobs, _init_worker, (slob_path, scratch, vol, lang, dict_bytes, limit),
                       maxtasksperchild=4000)
        try:
            done = 0
            last_report = 0.0
            last_pct = [-10]   # per-volume, so annotations restart for each volume
            total = len(chunks) * chunk_size
            for done, _ in enumerate(pool.imap_unordered(_convert_chunk, chunks, chunksize=1), 1):
                # Time-based reporting: a stalled pool must be visible within a minute,
                # not after the next count milestone. CI logs are the only window we
                # have into a 6-hour job.
                now = time.time()
                if verbose and (now - last_report >= REPORT_EVERY or done == len(chunks)):
                    last_report = now
                    arts = done * chunk_size
                    elapsed = now - t0
                    rate = arts / elapsed if elapsed else 0
                    eta = (total - arts) / rate / 60 if rate else 0
                    print("  %s: %d/%d chunks, ~%d/%d articles, %.1f art/s, ETA %.0f min"
                          % (vol, done, len(chunks), arts, total, rate, eta), flush=True)
                    # ::notice:: annotations appear on the run page and survive the
                    # log truncation GitHub applies to long steps.
                    if os.environ.get("GITHUB_ACTIONS") and total:
                        pct = 100 * arts // total
                        if pct >= last_pct[0] + 10:
                            last_pct[0] = pct
                            print("::notice::%s %d%% (%d articles, %.1f art/s, ETA %.0f min)"
                                  % (vol, pct, arts, rate, eta), flush=True)
        finally:
            pool.close()
            pool.join()
        n = _merge_workers(con, scratch, vol, next_id, verbose)
    else:
        _init_worker(slob_path, scratch, vol, lang,
                     (con.execute("SELECT data FROM dict WHERE lang=? LIMIT 1", (lang,)).fetchone() or [None])[0],
                     limit)
        last_report = 0.0
        total = len(chunks) * chunk_size
        for i, chunk in enumerate(chunks, 1):
            _convert_chunk(chunk)
            now = time.time()
            if verbose and (now - last_report >= REPORT_EVERY or i == len(chunks)):
                last_report = now
                arts = i * chunk_size
                rate = arts / max(now - t0, 1)
                print("  %s: %d/%d chunks, ~%d/%d articles, %.1f art/s, ETA %.0f min"
                      % (vol, i, len(chunks), arts, total, rate, (total - arts) / max(rate, 0.1) / 60),
                      flush=True)
        n = _merge_workers(con, scratch, vol, next_id, verbose)

    con.execute("INSERT OR REPLACE INTO meta VALUES(?,?)", ("complete:" + vol, str(n)))
    con.commit()
    if verbose:
        print("volume %s: %d articles in %.0fs" % (vol, n, time.time() - t0), flush=True)
    return next_id + n


def _merge_workers(con, scratch, vol, next_id, verbose):
    """Fold the worker DBs into the main file, assigning doc ids and resolving edges.

    Workers key everything by *title*; ids are assigned here once, so they are dense and
    independent of which worker handled which bin. Articles keep their key as the link to
    the fts row (a contentless fts stores no values, so rowid is the only handle).
    """
    import glob

    parts = sorted(glob.glob(os.path.join(scratch, "%s.w*.db" % vol)))
    if verbose:
        print("  merging %d worker database(s)" % len(parts), flush=True)
    key2id = {}
    edges = []
    for p in parts:
        con.execute("ATTACH DATABASE ? AS w", (p,))
        con.execute(
            f"INSERT OR REPLACE INTO {ARTICLES}"
            f" SELECT {ARTICLES_SEL} FROM w.articles")
        for key, slug, norm, b, i, lat, lon in con.execute(
                "SELECT key,slug,norm,bin,item,lat,lon FROM w.docs").fetchall():
            did = key2id.get(key)
            if did is None:
                did = key2id[key] = next_id + len(key2id)
                con.execute(
                    f"INSERT INTO {DOCS}"
                    " VALUES(?,?,?,?,?,?,?,?,?)", (did, key, norm, vol, b, i, lat, lon, slug))
        con.execute("INSERT OR REPLACE INTO refs(norm,key,vol,bin,item)"
                    " SELECT norm,key,vol,bin,item FROM w.docs")
        for key, text in con.execute("SELECT key,text FROM w.stage").fetchall():
            con.execute("INSERT OR REPLACE INTO fts_stage(key,vol,bin,item,text)"
                        " VALUES(?,?,?,?,?)", (key, vol, 0, 0, text))
        edges.extend(con.execute("SELECT src,dst FROM w.edges").fetchall())
        # worker rows are (folded surface form, surface form, article key)
        for norm, surface, src_key in con.execute(
                "SELECT norm,key,src_key FROM w.aliases").fetchall():
            did = key2id.get(src_key)
            if did is not None:
                con.execute("INSERT OR IGNORE INTO aliases VALUES(?,?,?)", (norm, did, surface))
        con.commit()
        con.execute("DETACH DATABASE w")
        for suf in ("", "-wal", "-shm"):
            try:
                os.unlink(p + suf)
            except OSError:
                pass

    # edges arrive as (src title, dst title); keep the pairs whose ends became docs
    pairs = {(key2id[a], key2id[b]) for a, b in edges
             if a in key2id and b in key2id and a != b}
    con.executemany("INSERT OR IGNORE INTO edges VALUES(?,?)", sorted(pairs))

    # fts: one row per article, rowid taken from the article row it indexes
    con.execute(
        f"INSERT INTO {FTS_WITH_ROWID}"
        " SELECT s.key,s.vol,s.bin,s.item,s.text,a.rowid"
        " FROM fts_stage s JOIN articles a ON a.key = s.key")
    # fts_stage is kept: the merge rebuilds the fts from it (a contentless fts cannot
    # be copied), and merge_corpus drops it from the shipped file.
    con.commit()
    return len(key2id)


def _resolve_edges(con, edgelists):
    """(src_id, [target titles]) -> (src_id, dst_id) for targets that exist.

    Doc ids are only known once the articles are written, and a link to an article
    that was skipped must not become an orphan edge, so this runs after the pass.
    """
    out = []
    for src, titles in edgelists:
        rows = con.execute(
            "SELECT id FROM docs WHERE key IN (%s)" % ",".join("?" * len(titles)), titles
        ).fetchall() if titles else []
        for (dst,) in rows:
            if dst != src:
                out.append((src, dst))
    return out


def _flush(con, arts, refs, ftses, docs, edgelists):
    """Write one batch, pairing each article with its FTS row by rowid.

    A contentless FTS5 table stores no column values — `SELECT text FROM fts` is NULL —
    so the rowid is the *only* link between an article and its terms. It must be
    assigned explicitly here and preserved by the merge, otherwise search silently
    returns nothing after a merge (verified: joining by the key column cannot work).
    """
    if arts:
        # lastrowid from the insert itself: a SELECT rowid per article doubled the
        # write cost of the whole pass (measured 12 articles/s on a real volume).
        by_key = {}
        for row in arts:
            cur = con.execute(
                f"INSERT OR REPLACE INTO {ARTICLES}"
                " VALUES(?,?,?,?,?,?,?,?,?)", row)
            by_key[row[0]] = cur.lastrowid
        rows = [(by_key[k], k, v, b, i, t) for (k, v, b, i, t) in ftses if k in by_key]
        con.executemany("INSERT INTO fts_stage(rowid,key,vol,bin,item,text) VALUES(?,?,?,?,?,?)", rows)
        con.executemany("INSERT INTO fts(key,vol,bin,item,text,rowid) "
                        "SELECT key,vol,bin,item,text,rowid FROM fts_stage WHERE rowid=?",
                        [(r[0],) for r in rows])
    if refs:
        con.executemany("INSERT OR REPLACE INTO refs VALUES(?,?,?,?,?)", refs)
    if docs:
        con.executemany("INSERT OR REPLACE INTO docs VALUES(?,?,?,?,?,?,?,?,?)", docs)
    for src, targets in edgelists:
        con.executemany("INSERT OR IGNORE INTO edges VALUES(?,?)",
                        [(src, d) for d in set(targets)])
    con.commit()


def main():
    import argparse

    ap = argparse.ArgumentParser()
    ap.add_argument("--db", required=True)
    ap.add_argument("--lang", required=True)
    ap.add_argument("--limit", type=int, default=None, help="articles per volume (debug)")
    ap.add_argument("--jobs", type=int, default=0, help="worker processes")
    ap.add_argument("--chunk-size", type=int, default=CHUNK_SIZE,
                    help="articles per worker task (default %d)" % CHUNK_SIZE)
    ap.add_argument("--shard", default=None, metavar="I/N",
                    help="take every N-th chunk, 1-based (split one volume across jobs)")
    ap.add_argument("--popularity", default=None, metavar="FILE",
                    help="pageviews file (title<TAB>views); most-viewed articles land in early chunks")
    ap.add_argument("slob", nargs="+")
    a = ap.parse_args()
    os.makedirs(os.path.dirname(os.path.abspath(a.db)) or ".", exist_ok=True)
    shard = None
    if a.shard:
        i, n = (int(x) for x in a.shard.replace("/", " ").split())
        if not (1 <= i <= n):
            ap.error("--shard I/N needs 1 <= I <= N")
        shard = (i - 1, n)
    popularity = load_popularity(a.popularity) if a.popularity else None
    build(a.db, a.slob, a.lang, a.jobs, a.limit, chunk_size=a.chunk_size, shard=shard,
          popularity=popularity)


if __name__ == "__main__":
    main()
