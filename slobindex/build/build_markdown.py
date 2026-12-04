#!/usr/bin/env python3
"""Convert one .slob volume into a markdown corpus (SQLite).

The slob stores exactly what the aard2 viewer renders: a reduced Wikipedia article
body as HTML, with a `<details id="a2-article-header">` table of contents and
stylesheet <link>s in front of every article. This turns each article into
markdown that keeps what a human needs — headings, lists, tables (including the
infobox grid), image links, footnotes — and drops only presentation:

  html -> markdown    headings ATX, tables GFM pipe tables, lists "-", images ![](),
                      <sup> footnotes, <math> passthrough
  dropped             the a2-article-header TOC, <link>/<script>/<style>,
                      data-mw-* attributes, Template:/Vorlage: maintenance text
  links               left relative (the dump's own form); the corpus keeps a
                      `slug` per article so a reader can resolve them

Measured on dewiki20261101-vol-03: markdown is ~0.46 of the HTML by size and
compresses better than the HTML does (zlib 65 KB vs 92 KB for a 423 KB article).

  python3 build_markdown.py --db corpus.db --lang de vol-01.slob vol-02.slob
  python3 build_markdown.py --db corpus.db --verify     # size/render report

Compression: zstd with a per-language dictionary (`wikidict`), trained from a sample
of the volume and stored in `dict(<lang>)` so the corpus is self-contained. Measured
on dewiki20261101-vol-03, per-article compression of markdown:

  zlib-6              0.260 of raw
  zstd-19             0.118 of raw
  zstd-19 + 110 KB    0.099 of raw   (-16 % vs zstd alone)
  zstd-19 + 256 KB    0.094 of raw
  zstd-19 + 512 KB    0.092 of raw   (not worth 5x the dictionary)

One dictionary per language, shared by every article, is also why the reader needs
no configuration: the dict is in the same file as the data.

Tables: articles(key, slug, lang, vol, bin, item, md BLOB, text TEXT, bytes_*)
  md   zstd(markdown, dict), the full article
  text plain text, for snippets/BM25 without decompressing
dict(name, lang, data)   -- the zstd dictionary, ~256 KB per language
"""
import argparse
import html as _html
import os
import re
import sqlite3
import sys
import time
import urllib.parse

import zstandard as zstd

from .. import slobread

SCHEMA = """
CREATE TABLE IF NOT EXISTS articles(
  key   TEXT PRIMARY KEY,
  slug  TEXT,
  lang  TEXT,
  vol   TEXT NOT NULL,
  bin   INTEGER NOT NULL,
  item  INTEGER NOT NULL,
  md    BLOB NOT NULL,          -- zlib(markdown)
  text  TEXT NOT NULL,          -- plain text (snippets, search)
  html_bytes INTEGER,           -- size of the source markup, for the ratio report
  md_bytes   INTEGER            -- size of the markdown, uncompressed
);
CREATE INDEX IF NOT EXISTS articles_slug ON articles(slug);
CREATE TABLE IF NOT EXISTS meta(name TEXT PRIMARY KEY, value TEXT);
CREATE TABLE IF NOT EXISTS dict(name TEXT PRIMARY KEY, lang TEXT, data BLOB);
"""

_TAG = re.compile(r"<[^>]*>")
_DROP_BLOCKS = re.compile(r"<(script|style|link|meta)\b[^>]*>.*?</\1>|<(link|meta)\b[^>]*/?>", re.S | re.I)
# the bundled header/TOC: <details id="a2-article-header"> … </details>
_A2_HEADER = re.compile(r'<details[^>]*id="a2-article-header".*?</details>', re.S | re.I)
# "Vorlage:Infobox …/Wartung/…" and "Template:…" maintenance strings that end up in cells
_TEMPLATE_NOISE = re.compile(r"(?:Vorlage|Template|Modul|Module):[^|\n<]{0,80}(?:/[^|\n<]{0,60})+")
_WS = re.compile(r"[ \t\r\f\v]+")
_NL3 = re.compile(r"\n{3,}")
_REFMARK = re.compile(r"\[\s*\d+\s*\]")
_ATTR_MW = re.compile(r'\s+data-mw[-a-z]*="[^"]*"', re.I)
# aard2 keeps the TeX source of every formula in data-tex and drops the rendered image:
#   <span class="mwe-math-element mwe-math-element-inline" data-tex="(x-x_M)^2 + (y-y_M)^2=r^2">
#     <img class="mwe-math-fallback-image-inline" ...></span>
# Recover it as markdown math ($…$ inline, $$…$$ when displaystyle) and drop the empty img.
_MATH_SPAN = re.compile(
    r'<span[^>]*class="[^"]*mwe-math-element[^"]*"[^>]*?(?:data-tex="([^"]*)")?[^>]*>.*?</span>',
    re.S | re.I,
)
_MATH_DISPLAY = re.compile(r'<span[^>]*class="[^"]*mwe-math-element-inline[^"]*"', re.I)


def _tex_attr(tag):
    m = re.search(r'data-tex="([^"]*)"', tag, re.I)
    return _html.unescape(m.group(1)) if m else None




def _fix_definition_colons(md):
    """markdownify renders <dd> as ": text" (a definition-list extension our markdown
    does not implement), and MediaWiki's indent idiom is <dl><dd>…</dd></dl> — often
    nested. Rather than re-implementing <dl> handling on HTML (which breaks on the
    unmatched tags these dumps contain), rewrite the markdown it produced:

      ": formula"            -> "$$formula$$"        one formula per indent line
      ": text"               -> "* text"             a plain indented line
      lines starting with " - " keep their content
    """
    out = []
    for line in md.split("\n"):
        stripped = line.lstrip()
        if stripped.startswith(": "):
            body = stripped[2:].strip()
            core = body.rstrip(" .;,")
            if core.startswith("$") and core.endswith("$") and core.count("$") == 2:
                # blank line around every display block: consecutive $$…$$ lines otherwise
                # collapse into one <p> and KaTeX can no longer see them as display math
                out.append("")
                out.append("$$%s$$" % core[1:-1])
                out.append("")
            else:
                out.append("* " + body)
            continue
        out.append(line)
    return re.sub(r"\n{3,}", "\n\n", "\n".join(out))


def _extract_math(markup):
    """Replace each mwe-math span by markdown math, using its data-tex source."""
    def repl(m):
        tag = m.group(0)
        tex = _tex_attr(tag[: tag.find(">") + 1]) or _tex_attr(tag)
        if not tex:
            return ""  # an image-only formula with no TeX: nothing to show
        tex = tex.replace("\n", " ").strip()
        display = "mwe-math-element-inline" not in tag[: tag.find(">") + 1]
        return ("\n\n$$%s$$\n\n" if display else "$%s$") % tex
    return _MATH_SPAN.sub(repl, markup)

_KEY_RE = re.compile(r'<a[^>]*id="view-online-link"[^>]*>([^<]{1,200})</a>', re.I)
_soup = None
_parser = None


def _pick_parser():
    """lxml is 5-10x faster than the stdlib parser and available in CI.

    The converter is CPU bound on parsing (measured: 19 ms parse vs 104 ms
    markdownify walk for a 50 KB article), so the parser choice is the cheapest
    speedup available. Termux has no lxml wheel for 3.14, where this falls back to
    html.parser.
    """
    try:
        import lxml  # noqa: F401

        return "lxml"
    except ImportError:
        return "html.parser"


def _bs(text):
    global _soup, _parser
    if _soup is None:
        from bs4 import BeautifulSoup

        _soup = BeautifulSoup
        _parser = _pick_parser()
    return _soup(text, _parser)


def slug_of(soup, fallback):
    """The article's own URL slug, decoded.

    The dump's hrefs are percent-escaped (`T%C3%BCbingen`). Store the *decoded* form
    (`Tübingen`, spaces as `_`) and let the HTTP layer encode it once: storing the
    escaped form means a browser URL gets encoded twice and the lookup misses.
    """
    a = soup.find("a", id="view-online-link")
    if a and a.get("href"):
        href = _html.unescape(a["href"])
        at = href.find("/wiki/")
        if at >= 0:
            s = href[at + len("/wiki/"):].split("#", 1)[0].strip()
            if s:
                try:
                    s = urllib.parse.unquote(s)
                except Exception:
                    pass
                return s.replace(" ", "_")
    return fallback.replace(" ", "_")


def html_to_markdown(markup):
    """slob HTML -> markdown, keeping structure that a human reads."""
    from markdownify import markdownify

    m = _A2_HEADER.sub(" ", markup, count=1)
    m = _extract_math(m)          # <span data-tex="…"><img></span>  ->  $…$
    m = _DROP_BLOCKS.sub(" ", m)
    m = _TEMPLATE_NOISE.sub(" ", m)
    m = _ATTR_MW.sub("", m)
    soup = _bs(m)
    # infobox and data tables are what people actually read: keep them as tables
    # strip= is pointless here: _DROP_BLOCKS already removed script/style/link, and
    # passing them makes markdownify walk for tags that are not there.
    out = markdownify(
        str(soup),
        heading_style="ATX",
        bullets="-",
        escape_asterisks=False,
        escape_underscores=False,
    )
    out = _WS.sub(" ", out)
    out = re.sub(r"[ \t]+\n", "\n", out)
    out = _NL3.sub("\n\n", out)
    out = _fix_definition_colons(out)
    return out.strip()


def html_to_text(markup, limit=None):
    """Plain text of the same markup (snippets, search)."""
    t = _A2_HEADER.sub(" ", markup, count=1)
    t = _DROP_BLOCKS.sub(" ", t)
    t = re.sub(r"</(p|div|li|h[1-6]|tr|table|figure|caption|dd|dt)>", "\n", t, flags=re.I)
    t = _TAG.sub(" ", t)
    t = _html.unescape(t).replace("\xa0", " ")
    t = _TEMPLATE_NOISE.sub(" ", t)
    t = _WS.sub(" ", t)
    t = _NL3.sub("\n\n", t).strip()
    t = _REFMARK.sub("", t)
    return t[:limit] if limit else t


DICT_SIZE = 110 * 1024
# Measured over 300 real articles: 19 -> 12 costs 3.7 % size and saves 64 % of the
# compression time (3.6 -> 1.3 ms/article). 3 and 6 are within 10 % on size but the
# gain past 12 is negligible, so 12 is the knee.
ZSTD_LEVEL = 12
DICT_TRAIN_SAMPLE = 1200


def train_dict(samples, size=DICT_SIZE):
    """Train a zstd dictionary (wikidict) from sample markdown documents."""
    if len(samples) < 8:
        return None
    try:
        return zstd.train_dictionary(size, samples)
    except Exception as e:
        print("  dictionary training failed (%s), continuing without" % e, file=sys.stderr)
        return None


def load_dict(con, lang):
    row = con.execute("SELECT data FROM dict WHERE lang=?", (lang,)).fetchone() if con else None
    return zstd.ZstdCompressionDict(row[0]) if row else None


# ---- parallel conversion -------------------------------------------------
# One process per worker; each writes a scratch SQLite for a slice of bins and the
# main process merges. Same shape as build_index.py: no writer contention, no giant
# WAL, and a worker dying takes only its slice with it.
W = {}


def _init_worker(slob_path, scratch_dir, vol, lang, dict_bytes, only, limit):
    W.clear()
    W.update(
        slob=slobread.Slob(slob_path),
        scratch=scratch_dir,
        vol=vol,
        lang=lang,
        only=only,
        limit=limit,
        out=None,
        n=0,
        cctx=zstd.ZstdCompressor(level=ZSTD_LEVEL, dict_data=zstd.ZstdCompressionDict(dict_bytes))
        if dict_bytes
        else zstd.ZstdCompressor(level=ZSTD_LEVEL),
    )


def _worker_db():
    if W["out"] is None:
        import multiprocessing as mp

        wid = mp.current_process()._identity[0] if mp.current_process()._identity else 0
        path = os.path.join(W["scratch"], "%s.w%d.db" % (W["vol"], wid))
        con = sqlite3.connect(path)
        con.executescript(
            "PRAGMA journal_mode=OFF;PRAGMA synchronous=OFF;PRAGMA cache_size=-65536;"
            "CREATE TABLE IF NOT EXISTS arts(key TEXT PRIMARY KEY, slug TEXT, lang TEXT,"
            " vol TEXT, bin INT, item INT, md BLOB, text TEXT, html_bytes INT, md_bytes INT);"
        )
        W["out"] = con
    return W["out"]


def _convert(bin_index):
    """Convert every article in one bin of the slob into this worker's scratch DB."""
    slob = W["slob"]
    try:
        items = slob.get_bin(bin_index)["items"]
    except Exception:
        return W["n"]
    con = _worker_db()
    rows = []
    for item in range(len(items)):
        if W["limit"] and W["n"] >= W["limit"]:
            break
        try:
            ctype, markup = slob.get(bin_index, item)
        except Exception:
            continue
        if not markup or "html" not in (ctype or "html"):
            continue
        # The refs table is authoritative: the page header follows redirects and says
        # "Kreis" where the article is "Kreis (Geometrie)". The header is only the
        # fallback, and an article with neither must not be dropped silently.
        key = ref_titles().get((bin_index, item)) or markup_key(markup)
        if not key or key.startswith("~/"):
            continue
        if W["only"] and key not in W["only"]:
            continue
        try:
            md = html_to_markdown(markup)
        except Exception:
            continue
        if not md:
            continue
        mdz = W["cctx"].compress(md.encode("utf-8"))
        rows.append((key, slug_of(_bs(markup[:4000]), key), W["lang"], W["vol"],
                     bin_index, item, mdz, html_to_text(markup),
                     len(markup.encode("utf-8")), len(md.encode("utf-8"))))
        W["n"] += 1
        if len(rows) >= 200:
            con.executemany("INSERT OR REPLACE INTO arts VALUES(?,?,?,?,?,?,?,?,?,?)", rows)
            rows.clear()
    if rows:
        con.executemany("INSERT OR REPLACE INTO arts VALUES(?,?,?,?,?,?,?,?,?,?)", rows)
    con.commit()
    return W["n"]


_REF_TITLES = {}


def ref_titles():
    """(bin, item) -> title, read once per worker from the slob's refs table."""
    if not _REF_TITLES:
        for key, b, i, frag in W["slob"].iter_refs():
            if not frag:
                _REF_TITLES.setdefault((b, i), key)
    return _REF_TITLES


def _is_android():
    return "android" in sys.platform or os.environ.get("ANDROID_ROOT") is not None


def markup_key(markup):
    """The article's own title, from the header link the slob puts in every page."""
    m = _KEY_RE.search(markup[:4000])
    return _html.unescape(m.group(1)).strip() if m else None


def iter_articles(slob, skip_assets=True, only=None):
    """(key, bin, item, markup) for every article in the slob (or just `only`)."""
    for key, b, i, frag in slob.iter_refs():
        if skip_assets and (key.startswith("~/") or frag):
            continue
        if only and key not in only:
            continue
        try:
            ctype, markup = slob.get(b, i)
        except Exception:
            continue
        if not markup or "html" not in (ctype or "html"):
            continue
        yield key, b, i, markup


def build(db_path, slob_path, lang, limit=None, verbose=True, only=None, jobs=0):
    vol = os.path.basename(slob_path).replace(".slob", "")
    con = sqlite3.connect(db_path)
    con.executescript("PRAGMA journal_mode=WAL;PRAGMA synchronous=OFF;" + SCHEMA)
    if con.execute("SELECT 1 FROM meta WHERE name=?", ("complete:" + vol,)).fetchone():
        print("already complete:", vol)
        con.close()
        return None
    con.execute("INSERT OR REPLACE INTO meta VALUES(?,?)", ("lang:" + vol, lang))
    con.execute("INSERT OR REPLACE INTO meta VALUES(?,?)", ("format", "markdown-2-zstd"))
    con.commit()

    slob = slobread.Slob(slob_path)
    t0 = time.time()

    # ---- phase 1: one dictionary per language, trained once ----
    dic = load_dict(con, lang)
    if dic is None:
        samples = []
        for key, b, i, markup in iter_articles(slob, only=only):
            try:
                md = html_to_markdown(markup)
            except Exception:
                continue
            if md:
                samples.append(md.encode("utf-8"))
            if len(samples) >= DICT_TRAIN_SAMPLE:
                break
        dic = train_dict(samples)
        if dic is not None:
            con.execute(
                "INSERT OR REPLACE INTO dict VALUES(?,?,?)", ("wiki:%s" % lang, lang, dic.as_bytes())
            )
            con.commit()
            print("dictionary for %s: %d bytes (from %d samples, %.0fs)"
                  % (lang, len(dic.as_bytes()), len(samples), time.time() - t0), flush=True)
    cctx = zstd.ZstdCompressor(level=ZSTD_LEVEL, dict_data=dic) if dic else zstd.ZstdCompressor(level=ZSTD_LEVEL)

    # ---- phase 2: convert every article ----
    scratch = os.path.join(os.path.dirname(os.path.abspath(db_path)), "scratch_md")
    os.makedirs(scratch, exist_ok=True)
    if not jobs:
        # Android's seccomp filter kills multiprocessing workers (SIGSYS) partway
        # through a long run, so the pool is off by default there and on everywhere
        # else. `--jobs N` still forces it.
        jobs = 1 if _is_android() else max(1, (os.cpu_count() or 2))
    nslobs = slob.store_count
    tasks = list(range(nslobs))
    if jobs and jobs > 1 and not only:
        import multiprocessing as mp

        pool = mp.Pool(
            jobs,
            _init_worker,
            (slob_path, scratch, vol, lang, dic.as_bytes() if dic else None, None, limit),
            # No maxtasksperchild: recycle cost is 0.5 s of iter_refs per child, and a
            # 2000-task lifetime is long enough that a leak would be caught in CI
            # anyway. Each worker also builds ref_titles() once (see _init_worker).
            maxtasksperchild=4000,
        )
        t1 = time.time()
        try:
            done = 0
            # chunksize=1: bins are uneven (97..400 articles each), so batching them
            # leaves workers idle behind the slowest bin in a chunk.
            for done, _cnt in enumerate(pool.imap_unordered(_convert, tasks, chunksize=1), start=1):
                if verbose and done % 400 == 0:
                    print("  bins %d/%d (%.0fs)" % (done, nslobs, time.time() - t1), flush=True)
        finally:
            pool.close()
            pool.join()
        # merge the worker databases
        import glob

        parts = sorted(glob.glob(os.path.join(scratch, "%s.w*.db" % vol)))
        if verbose:
            print("  merging %d worker database(s) from %s" % (len(parts), scratch), flush=True)
        for p in parts:
            con.execute("ATTACH DATABASE ? AS w", (p,))
            con.execute(
                "INSERT OR REPLACE INTO articles(key,slug,lang,vol,bin,item,md,text,html_bytes,md_bytes)"
                " SELECT key,slug,lang,vol,bin,item,md,text,html_bytes,md_bytes FROM w.arts"
            )
            con.commit()
            con.execute("DETACH DATABASE w")
            for suf in ("", "-wal", "-shm"):
                try:
                    os.unlink(p + suf)
                except OSError:
                    pass
        n, tot_html, tot_md, tot_z = con.execute(
            "SELECT count(*), coalesce(sum(html_bytes),0), coalesce(sum(md_bytes),0),"
            " coalesce(sum(length(md)),0) FROM articles WHERE vol=?", (vol,)
        ).fetchone()
    else:
        n = tot_html = tot_md = tot_z = skipped = 0
        batch = []
        for key, b, i, markup in iter_articles(slob, only=only):
            if limit and n >= limit:
                break
            try:
                md = html_to_markdown(markup)
            except Exception as e:
                skipped += 1
                if skipped <= 5:
                    print("  skip %r: %s" % (key, e), file=sys.stderr)
                continue
            if not md:
                continue
            text = html_to_text(markup)
            mdz = cctx.compress(md.encode("utf-8"))
            batch.append((key, slug_of(_bs(markup[:4000]), key), lang, vol, b, i, mdz, text,
                          len(markup.encode("utf-8")), len(md.encode("utf-8"))))
            tot_html += len(markup.encode("utf-8"))
            tot_md += len(md.encode("utf-8"))
            tot_z += len(mdz)
            n += 1
            if len(batch) >= 500:
                con.executemany("INSERT OR REPLACE INTO articles VALUES(?,?,?,?,?,?,?,?,?,?)", batch)
                con.commit()
                batch.clear()
                if verbose and n % 5000 == 0:
                    print("  %d articles, %.1f MB html -> %.1f MB md -> %.1f MB zstd (%.0fs)"
                          % (n, tot_html / 1e6, tot_md / 1e6, tot_z / 1e6, time.time() - t0), flush=True)
        if batch:
            con.executemany("INSERT OR REPLACE INTO articles VALUES(?,?,?,?,?,?,?,?,?,?)", batch)
        con.commit()
    con.execute("INSERT OR REPLACE INTO meta VALUES(?,?)", ("complete:" + vol, str(n)))
    con.execute("INSERT OR REPLACE INTO meta VALUES(?,?)", ("built:" + vol, time.strftime("%F %T")))
    con.commit()
    con.close()
    print("volume %s: %d articles, %.1f MB html -> %.1f MB md -> %.1f MB zstd (%.3f of html) in %.0fs"
          % (vol, n, tot_html / 1e6, tot_md / 1e6, tot_z / 1e6, tot_z / max(tot_html, 1),
             time.time() - t0), flush=True)
    return n


def verify(db_path, lang=None):
    """Report the corpus: sizes, structural coverage, sample rendering."""
    con = sqlite3.connect("file:%s?mode=ro" % db_path, uri=True)
    q = "SELECT count(*), sum(html_bytes), sum(md_bytes), sum(length(md)) FROM articles"
    n, hb, mb, zb = con.execute(q).fetchone()
    dsz = con.execute("SELECT sum(length(data)) FROM dict").fetchone()[0] or 0
    print("articles      %d" % n)
    print("html          %.1f MB" % (hb / 1e6))
    print("markdown      %.1f MB  (%.2f of html)" % (mb / 1e6, mb / max(hb, 1)))
    print("zstd(md)      %.1f MB  (%.3f of html)" % (zb / 1e6, zb / max(hb, 1)))
    print("dictionary    %.1f KB" % (dsz / 1e3))
    print("total on disk %.1f MB  (%.3f of the source markup)" % ((zb + dsz) / 1e6, (zb + dsz) / max(hb, 1)))
    print()
    # structural coverage on a sample: does the markdown keep what a reader needs?
    dic = load_dict(con, lang)
    dctx = zstd.ZstdDecompressor(dict_data=dic) if dic else zstd.ZstdDecompressor()
    sample = con.execute("SELECT key, md FROM articles ORDER BY random() LIMIT 5000").fetchall()
    feats = dict.fromkeys(("## heading", "| table |", "\n- list", "![](", "[link](", "| Basisdaten"), 0)
    for _k, mdz in sample:
        md = dctx.decompress(mdz, max_output_size=8 << 20).decode("utf-8", "replace")
        if "\n## " in md or md.startswith("## "):
            feats["## heading"] += 1
        if "\n|" in md:
            feats["| table |"] += 1
        if "\n- " in md:
            feats["\n- list"] += 1
        if "![](" in md:
            feats["![]("] += 1
        if "](" in md:
            feats["[link]("] += 1
        if "Basisdaten" in md:
            feats["| Basisdaten"] += 1
    print("coverage over %d random articles:" % len(sample))
    for k, v in feats.items():
        print("  %-14s %5d  (%.0f%%)" % (k, v, 100.0 * v / max(len(sample), 1)))
    con.close()
    return n


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--db", default="corpus.db")
    ap.add_argument("--lang", default="de")
    ap.add_argument("--limit", type=int, default=None, help="articles per volume (debug)")
    ap.add_argument("--jobs", type=int, default=0, help="worker processes (default: cpu count)")
    ap.add_argument("--only", default=None,
                    help="comma-separated titles to convert (debug: build a tiny corpus from named articles)")
    ap.add_argument("--verify", action="store_true", help="report instead of build")
    ap.add_argument("slob", nargs="*")
    a = ap.parse_args()
    if a.verify:
        return verify(a.db, a.lang)
    if not a.slob:
        ap.error("no slob given")
    only = {x.strip() for x in a.only.split(",")} if a.only else None
    for p in a.slob:
        build(a.db, p, a.lang, a.limit, only=only, jobs=a.jobs)
    verify(a.db, a.lang)
    return None


if __name__ == "__main__":
    main()
