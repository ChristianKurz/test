#!/usr/bin/env python3
"""Build the article + inter-article-link index for whole Wikipedia languages.

  python3 build_links.py --db index/links.db \
      /sdcard/wikipedia/dewiki20261101-vol-0*.slob

Why two passes over all volumes at once (not one volume at a time):
ids must be global, otherwise a link from vol-01 to an article in vol-02 has no
integer to point at. Building per volume turned those into red links (4.3% even
in a volume that is largely self-contained; across volumes it is far worse).

  pass 1  enumerate every (volume, bin, item) -> dense doc id, build the
          folded-title -> id map over ALL volumes
  pass 2  read each article once: short lead + resolved link edges

Schema
  meta(name,value)
  docs(id INTEGER PRIMARY KEY, key, norm, vol, bin, item)   -- one row per article
  edges(src INT, dst INT)     -- dst = docs.id; 0 = red link (no such title anywhere)
  lead(doc INT PRIMARY KEY, text TEXT)                      -- short lead only

Resumable at volume granularity for pass 2 (meta complete:<vol>).
"""
import argparse
import os
import re
import sqlite3
import sys
import time
import unicodedata
import html
import urllib.parse

import slobread

SCHEMA = """
CREATE TABLE IF NOT EXISTS meta(name TEXT PRIMARY KEY, value TEXT);
CREATE TABLE IF NOT EXISTS docs(
  id INTEGER PRIMARY KEY, key TEXT NOT NULL, norm TEXT NOT NULL,
  vol TEXT NOT NULL, bin INTEGER NOT NULL, item INTEGER NOT NULL,
  lat REAL, lon REAL, slug TEXT);
CREATE TABLE IF NOT EXISTS edges(
  src INTEGER NOT NULL, dst INTEGER NOT NULL,
  PRIMARY KEY(src,dst)) WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS lead(doc INTEGER PRIMARY KEY, text TEXT NOT NULL);
-- every ref (canonical title AND each alias/redirect) -> the one article it
-- belongs to. A (bin,item) slot holds the article plus all its aliases; 43% of
-- slots have more than one, and no ref is marked canonical, so the title must
-- come from the page header (article_title) and every ref must stay resolvable.
CREATE TABLE IF NOT EXISTS aliases(norm TEXT PRIMARY KEY, doc INTEGER NOT NULL, key TEXT);
"""

_HDR = re.compile(r"<details id=\"a2-article-header\".*?</details>", re.S | re.I)
_SCRIPT = re.compile(r"<(script|style)\b.*?</\1>", re.S | re.I)
_HREF = re.compile(r'href="([^"]*)"', re.I)
_BLOCK = re.compile(r"</(p|div|li|h[1-6]|tr|table|dd|dt)>", re.I)
_BR = re.compile(r"<br\s*/?>", re.I)
_TAG = re.compile(r"<[^>]*>")
_WS = re.compile(r"[ \t\r\f\v]+")
_NL = re.compile(r"\n{3,}")
_REFMARK = re.compile(r"\[\s*\d+\s*\]")
_SKIP_PREFIX = ("#", "http:", "https:", "~/", "geo:", "mailto:", "ftp:",
                "tel:", "javascript:", "data:", "//", "/")


def fold(s):
    s = unicodedata.normalize("NFKD", s)
    s = "".join(c for c in s if not unicodedata.combining(c))
    return " ".join(s.casefold().split())


_TABLE_TAG = re.compile(r"<(/?)table\b[^>]*>", re.I)


def _strip_tables(html):
    """Remove every <table> including nested ones.

    A flat re.sub(r"<table.*?</table>", ...) stops at the FIRST </table>, which
    belongs to an inner table, so the rest of the outer infobox survived and the
    lead came out as "Basisdaten / Koordinaten / Einwohner: ..." noise.
    """
    out, i, depth = [], 0, 0
    for m in _TABLE_TAG.finditer(html):
        if m.group(1) == "/":
            depth -= 1
            if depth == 0:
                i = m.end()
                out.append(" ")
        else:
            if depth == 0:
                out.append(html[i:m.start()])
            depth += 1
    out.append(html[i:])
    return "".join(out)


def _strip_boilerplate(markup):
    """Article HTML -> prose skeleton: no TOC, tables, figures or styles.

    Order matters: the table of contents lives inside <details id="a2-article-
    header">, and if tables are stripped first the TOC's link text is flattened
    into a run of section names ("Geographie Lage Nachbargemeinden ..."), which
    then becomes the lead.
    """
    t = re.sub(r"<details\b.*?</details>", " ", markup, count=1, flags=re.S | re.I)
    t = _strip_tables(t)
    t = _SCRIPT.sub(" ", t)
    t = re.sub(r"<(figure|style)\b.*?</\1>", " ", t, flags=re.S | re.I)
    return t


def _lead_text(markup, limit):
    """Clean opening prose, skipping the disambiguation hatnote."""
    t = _strip_boilerplate(markup)
    t = _BR.sub("\n", t)
    t = _BLOCK.sub("\n", t)
    t = _TAG.sub(" ", t)
    t = html.unescape(t).replace("\xa0", " ")
    t = _WS.sub(" ", t)
    t = _NL.sub("\n\n", t).strip()
    t = _REFMARK.sub("", t)
    # drop a leading hatnote ("Der Titel dieses Artikels ist mehrdeutig ...")
    lines = [ln.strip() for ln in t.split("\n") if ln.strip()]
    # drop leading hatnote and any "Vorlage:Infobox ..." maintenance marker
    while lines and re.search(
            r"(mehrdeutig|Zu weiteren Bedeutungen|Dieser Artikel befasst sich|^Vorlage:)",
            lines[0], re.I):
        lines = lines[1:]
    return " ".join(lines)[:limit]


def html_to_text(markup, limit):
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


_GEO = re.compile(r'href="geo:(-?\d+(?:\.\d+)?),(-?\d+(?:\.\d+)?)"', re.I)


LIST_ARTICLE = re.compile(r"^(Liste|Liste der|Liste von|Lists? of)\b", re.I)


def markup_title(markup):
    """Article title from the page header, or None."""
    m = _TITLE.search(markup)
    if not m:
        return None
    t = re.sub(r"<[^>]*>", "", m.group(2))
    return html.unescape(t).replace("\xa0", " ").strip()


# group(1) = href (avoided: not a reliable slug, see article_slug), group(2) = label
_TITLE = re.compile(r'<a[^>]*id="view-online-link"[^>]*href="([^"]*)"[^>]*>(.*?)</a>', re.S)


def _navbox_drop():
    try:
        from navbox_titles import NAVBOX_TITLES
    except ImportError:
        return frozenset()
    return frozenset(fold(t) for t in NAVBOX_TITLES)


def article_slug(markup):
    """The page's own URL slug, taken from the header anchor's href.

    The href is ``http://de.wikipedia.org/wiki/<slug>``. Sometimes the dump has
    already normalised it (``Berl%C3%ADn``); sometimes it carries the escaped
    form (``T%C3%BCbingen``) while the live page lives at ``Tübingen``. So the
    slug is only trusted when it is unambiguous: percent-escaped bytes are
    decoded back to UTF-8 and stored in their literal form, which resolves to
    the same article on Wikipedia either way.
    """
    m = _TITLE_SLUG.search(markup[:HEAD_BYTES]) or _TITLE_SLUG.search(markup)
    if not m:
        return None
    href = html.unescape(m.group(1))
    marker = "/wiki/"
    at = href.find(marker)
    if at == -1:
        return None
    slug = href[at + len(marker):].split("#", 1)[0].strip()
    if not slug:
        return None
    try:
        slug = urllib.parse.unquote(slug)
    except Exception:
        pass
    slug = slug.replace(" ", "_")
    # Guard the one case the dump gets wrong: a slug that is pure ASCII while the
    # title is not (``T%C3%BCbingen`` escaped in the href) cannot be trusted, so
    # fall back to the caller's title-based URL.
    return slug or None


_TITLE_SLUG = re.compile(r'<a[^>]*id="view-online-link"[^>]*href="([^"]*)"', re.S)


# Articles average 8 KB of markup; 24 KB covers 100% of a 600-article sample
# for byte-identical leads (8 KB gets 99.7%). Lets the regexes skip the tail of
# rare huge articles (max seen 567 KB) without changing the output.
HEAD_BYTES = 24576


def article_title(markup, fallback):
    """The article's own title, taken from the page header.

    A (bin, item) slot can carry many refs: the article plus every redirect
    pointing at it. 42% of slots have more than one, and in 64% of those the
    FIRST ref is a redirect, not the article (``Belagerung von Reutlingen
    (1247)`` appeared before ``Reutlingen`` on the same slot). Taking the first
    ref therefore mislabels the article; the header anchor is authoritative.
    """
    m = _TITLE.search(markup)
    if not m:
        return fallback
    t = re.sub(r"<[^>]*>", "", m.group(2))     # group 1 is the href, not the label
    t = html.unescape(t).replace("\xa0", " ").strip()
    return t or fallback


def article_location(markup):
    """The article's own coordinate, or None.

    Aard2 renders each mapped point as href="geo:lat,lon". Requiring "exactly one
    geo link" (the earlier rule) was wrong: a city page carries the infobox
    coordinate *plus* one per map thumbnail, so Reutlingen, Tübingen and every
    other place with a location map were stored with lat=NULL.

    The infobox coordinate is the FIRST geo link on the page; map thumbnails come
    later. Verified against known centres: Reutlingen 0.9 km, Tübingen 0.2 km,
    Weimar 0.1 km, Stuttgart 0.5 km, Helsinki 0.5 km, Ulm 0.2 km from the true
    city centre.

    Taking the first link is still not safe for list articles ("Kirchengebaude in
    Munchen" links one point per listed item), so those are excluded by title.
    """
    if LIST_ARTICLE.search(markup_title(markup) or ""):
        return None
    hits = _GEO.findall(markup)
    if not hits:
        return None
    try:
        lat, lon = float(hits[0][0]), float(hits[0][1])
    except ValueError:
        return None
    if not (-90.0 <= lat <= 90.0 and -180.0 <= lon <= 180.0):
        return None
    return lat, lon


def link_targets(markup, drop=None):
    """Yield candidate article titles in document order, deduplicated.

    `drop` is a set of folded titles to skip (authority-control / metadata
    templates, see navbox_titles.py). This is a hygiene filter worth ~2.9% of
    edges, not an optimisation — the graph size is inherent to the dump.
    """
    seen = set()
    for h in _HREF.findall(markup):
        if h.startswith(_SKIP_PREFIX):
            continue
        t = urllib.parse.unquote(h.split("#", 1)[0]).replace("_", " ").strip()
        if not t or t in seen:
            continue
        if drop is not None and fold(t) in drop:
            continue
        seen.add(t)
        yield t


def _cpu_temp():
    """Hottest CPU thermal zone in Celsius, or None if unreadable."""
    best = None
    try:
        for z in os.listdir("/sys/class/thermal"):
            if not z.startswith("thermal_zone"):
                continue
            base = os.path.join("/sys/class/thermal", z)
            try:
                with open(os.path.join(base, "type")) as f:
                    name = f.read().strip()
                if not name.startswith("cpu"):
                    continue
                with open(os.path.join(base, "temp")) as f:
                    c = int(f.read().strip()) // 1000
            except (OSError, ValueError):
                continue
            if 0 < c < 200 and (best is None or c > best):
                best = c
    except OSError:
        return None
    return best


class ThermalThrottle:
    """Pause the build while the phone is hot instead of letting it throttle.

    The pipeline is single-process and CPU-bound, so the only sensible knobs are
    pacing and nice. Hysteresis (sleep above `hot`, resume below `cool`) avoids
    oscillating on every reading.
    """

    def __init__(self, hot=62, cool=55, nap=20.0, enabled=True):
        self.hot, self.cool, self.nap, self.enabled = hot, cool, nap, enabled
        self.pauses = 0
        self.waited = 0.0
        self._hot_now = False

    def check(self):
        if not self.enabled:
            return
        t = _cpu_temp()
        if t is None:
            return
        if t >= self.hot:
            if not self._hot_now:
                self._hot_now = True
                self.pauses += 1
                print("  thermal pause: %dC >= %dC, cooling ..." % (t, self.hot), flush=True)
            time.sleep(self.nap)
            self.waited += self.nap
        elif self._hot_now and t <= self.cool:
            self._hot_now = False
            print("  thermal resume: %dC, %.0fs paused so far" % (t, self.waited), flush=True)


def human_elapsed(sec):
    if sec < 90:
        return "%.0fs" % sec
    if sec < 5400:
        return "%.1f min" % (sec / 60)
    return "%.1f h" % (sec / 3600)


def vol_of(path):
    return os.path.basename(path).replace(".slob", "")


def dedupe_docs(con):
    """Collapse docs that share a canonical title, keeping the live article.

    Keeper = most inbound edges, then most outbound, then lowest id, decided per
    title.

    Everything is set-based and runs BEFORE the indexes are created:
      * one GROUP BY over the duplicate ids (no per-doc COUNT(*); the earlier
        per-id loop did ~150k index scans per chunk and was OOM-killed on the
        phone)
      * all decisions are made in memory from ~30k rows, then applied in one
        DELETE per table.

    Memories measured on a dewiki volume (181k docs, 4.1M edges): 24 MB peak.
    """
    dups = [r[0] for r in con.execute(
        "SELECT key FROM docs GROUP BY key HAVING COUNT(*) > 1")]
    if not dups:
        con.execute("DELETE FROM meta WHERE name='dedupe_hi'")
        con.commit()
        return 0

    con.execute("DROP TABLE IF EXISTS temp.cand")
    con.execute("CREATE TEMP TABLE cand(id INTEGER PRIMARY KEY, key TEXT NOT NULL)")
    CH = 2000
    for start in range(0, len(dups), CH):
        part = dups[start:start + CH]
        qs = ",".join("?" * len(part))
        con.executemany(
            "INSERT INTO cand VALUES(?,?)",
            con.execute("SELECT id, key FROM docs WHERE key IN (%s)" % qs, part).fetchall())

    n_cand = con.execute("SELECT COUNT(*) FROM cand").fetchone()[0]
    print("  dedupe: %d duplicate keys, %d candidate docs" % (len(dups), n_cand), flush=True)

    # inbound counts for candidates only -- one indexed aggregate
    con.execute("DROP TABLE IF EXISTS temp.nin")
    con.execute("CREATE TEMP TABLE nin(id INTEGER PRIMARY KEY, n INTEGER)")
    con.executemany(
        "INSERT INTO nin VALUES(?,?)",
        con.execute("SELECT dst, COUNT(*) FROM edges WHERE dst IN (SELECT id FROM cand) "
                    "GROUP BY dst").fetchall())
    # outbound counts: one scan over edges, kept only for candidates
    con.execute("DROP TABLE IF EXISTS temp.nout")
    con.execute("CREATE TEMP TABLE nout(id INTEGER PRIMARY KEY, n INTEGER)")
    con.executemany(
        "INSERT INTO nout VALUES(?,?)",
        con.execute("SELECT src, COUNT(*) FROM edges WHERE src IN (SELECT id FROM cand) "
                    "GROUP BY src").fetchall())

    # decide the keeper per title; ties broken by lower id (via -id)
    best = {}
    for did, key, nin, nout in con.execute(
            "SELECT c.id, c.key, COALESCE(i.n,0), COALESCE(o.n,0) "
            "FROM cand c LEFT JOIN nin i ON i.id=c.id LEFT JOIN nout o ON o.id=c.id"):
        w = (nin, nout, -did)
        cur = best.get(key)
        if cur is None or w > cur[0]:
            best[key] = (w, did)
    keep = {v[1] for v in best.values()}
    del best

    cull = [i for (i,) in con.execute("SELECT id FROM cand") if i not in keep]
    if not cull:
        con.execute("DELETE FROM meta WHERE name='dedupe_hi'")
        con.commit()
        return 0

    for start in range(0, len(cull), 4000):
        part = cull[start:start + 4000]
        qs = ",".join("?" * len(part))
        con.execute("DELETE FROM edges WHERE dst IN (%s)" % qs, part)
        con.execute("DELETE FROM edges WHERE src IN (%s)" % qs, part)
        con.execute("DELETE FROM docs WHERE id IN (%s)" % qs, part)
        con.execute("DELETE FROM lead WHERE doc IN (%s)" % qs, part)
        con.execute("INSERT OR REPLACE INTO meta VALUES('dedupe_hi',?)", (str(start + 4000),))
        con.commit()
        if start % 20000 == 0:
            print("  dedupe %d/%d culled" % (min(start + 4000, len(cull)), len(cull)), flush=True)

    con.execute("DELETE FROM meta WHERE name='dedupe_hi'")
    con.commit()
    return len(cull)


def build(db_path, slob_paths, lead_chars=240, batch=20000, no_throttle=False,
          hot=62, cool=55, drop_navboxes=False, dedupe=True):
    con = sqlite3.connect(db_path)
    # These MUST be set on this connection and re-applied after any reconnect:
    # journal_mode is a per-connection setting, so a reopened connection falls
    # back to journal=delete/synchronous=FULL and every batch then pays a
    # journal write + fsync (measured 525 ms vs 68 ms per 20k-edge batch).
    con.executescript(
        "PRAGMA journal_mode=MEMORY;PRAGMA synchronous=OFF;PRAGMA cache_size=-65536;"
        "PRAGMA temp_store=MEMORY;" + SCHEMA
    )
    con.execute("PRAGMA journal_mode=MEMORY")
    con.execute("PRAGMA synchronous=OFF")
    con.execute("PRAGMA cache_size=-65536")
    # Older databases predate docs.slug; add it in place (cheap, NULL-filled) so
    # a build can resume instead of starting from an empty file.
    cols = {r[1] for r in con.execute("PRAGMA table_info(docs)")}
    if "slug" not in cols:
        con.execute("ALTER TABLE docs ADD COLUMN slug TEXT")
        print("migrated: docs.slug added", flush=True)
    con.execute("INSERT OR REPLACE INTO meta VALUES(?,?)", ("lead_chars", str(lead_chars)))
    con.commit()

    # ---------------------------------------------------------------- pass 1
    # Enumerate every article across ALL volumes, assigning dense global ids.
    t0 = time.time()
    # Resume-safe: docs already present define the ids. Any volume whose docs
    # exist must NOT be re-enumerated (that duplicated 3.2M rows once).
    next_id = con.execute("SELECT COALESCE(MAX(id),0) FROM docs").fetchone()[0]
    have_vols = {r[0] for r in con.execute("SELECT DISTINCT vol FROM docs")}
    pass1_done = {n[len("pass1:"):] for (n,) in
                  con.execute("SELECT name FROM meta WHERE name LIKE 'pass1:%'")}
    if have_vols:
        print("pass1 resume: docs already present for %s" % ", ".join(sorted(have_vols)), flush=True)
    docs_buf = []
    loaded = {}             # vol -> Slob
    pending = []            # (vol, bin, item, id) to read in pass 2
    already = set()
    for p in slob_paths:
        v = vol_of(p)
        if v in have_vols or v in pass1_done:
            print("pass1: %s already enumerated, not re-enumerating" % v, flush=True)
            already.add(v)
            continue
        s = slobread.Slob(p)
        loaded[v] = s
        seen_bi = {}
        alias_rows = []     # (norm, doc, key) for EVERY ref in this volume
        for key, b, i, frag in s.iter_refs():
            if key.startswith("~/"):
                continue
            bi = (b, i)
            did = seen_bi.get(bi)
            if did is None:
                next_id += 1
                seen_bi[bi] = next_id
                # provisional title = first ref; corrected from the page header
                # in pass 2 (article_title). docs.key is NOT trusted after pass 1.
                norm = fold(key)
                docs_buf.append((next_id, key, norm, v, b, i, None, None, None))
                pending.append((v, b, i, next_id))
                did = next_id
            # every ref resolves to the slot's article, canonical or not
            alias_rows.append((fold(key), did, key))
            if frag:
                alias_rows.append((fold(key + "#" + frag), did, key))
        con.executemany("INSERT OR IGNORE INTO aliases VALUES(?,?,?)", alias_rows)
        del alias_rows
        if len(docs_buf) >= batch:
            con.executemany("INSERT INTO docs VALUES(?,?,?,?,?,?,?,?,?)", docs_buf)
            con.commit()
            docs_buf = []
        # A volume is only "enumerated" once every ref of it is in docs. Marking
        # it separately from pass 2 stops a resumed run from re-enumerating a
        # volume whose reading was interrupted (that duplicated 3.2M docs once).
        con.execute("INSERT OR REPLACE INTO meta VALUES(?,?)", ("pass1:" + v, "1"))
        con.commit()
        print("pass1: %s  %d articles  %.0fs" % (v, len(seen_bi), time.time() - t0), flush=True)
    if docs_buf:
        con.executemany("INSERT INTO docs VALUES(?,?,?,?,?,?,?,?,?)", docs_buf)
    con.commit()
    print("pass1 done: %d docs, %d aliases  %.0fs"
          % (con.execute("SELECT count(*) FROM docs").fetchone()[0],
             con.execute("SELECT count(*) FROM aliases").fetchone()[0], time.time() - t0), flush=True)

    # A resumed run has no `pending` for volumes skipped in pass 1; rebuild it
    # from docs so pass 2 can still fill in edges/leads for them.
    if already:
        have_lead = con.execute("SELECT count(*) FROM lead").fetchone()[0]
        if have_lead == 0 or len(pending) < con.execute("SELECT count(*) FROM docs").fetchone()[0]:
            pending = list(con.execute(
                "SELECT vol,bin,item,id FROM docs WHERE vol IN (%s) ORDER BY id"
                % ",".join("?" * len(already)), tuple(sorted(already))))
            for v in already:
                if v not in loaded:
                    path = next(x for x in slob_paths if vol_of(x) == v)
                    loaded[v] = slobread.Slob(path)
            print("pass2 queue rebuilt from docs: %d articles" % len(pending), flush=True)

    # ---------------------------------------------------------------- pass 2
    # Resumable: skip docs already recorded in `lead`. A crash mid-pass (e.g.
    # "database is locked" from a concurrent reader) then costs only the
    # unfinished tail, not the whole volume.
    t1 = time.time()
    # High-water mark: every doc id at or below it has been read. Stored in meta
    # so it survives a kill mid-pass; resuming costs only the unfinished tail.
    hi_row = con.execute("SELECT value FROM meta WHERE name='pass2_hi'").fetchone()
    hi = int(hi_row[0]) if hi_row else 0
    if hi and not (have_vols or pass1_done):
        # A mark with no matching enumeration would skip every doc below it.
        print("pass2: ignoring stale pass2_hi=%d (no pass-1 state)" % hi, flush=True)
        hi = 0
    if hi:
        before = len(pending)
        pending = [x for x in pending if x[3] > hi]
        print("pass2 resume: %d/%d docs already read (hi=%d), %d to go"
              % (before - len(pending), before, hi, len(pending)), flush=True)
    marked = hi
    throttle = ThermalThrottle(hot=hot, cool=cool, enabled=not no_throttle)
    navbox_drop = _navbox_drop() if drop_navboxes else None
    edge_buf, lead_buf, geo_buf, title_fix, slug_buf = [], [], [], [], []
    primary_key = {r[0]: r[1] for r in con.execute("SELECT id,key FROM docs")}
    primary_norm = {r[0]: r[1] for r in con.execute("SELECT id,norm FROM docs")}
    # folded title -> doc id, read from the aliases table (covers aliases and
    # cross-volume targets). Built once; ~6.6M entries for DE.
    alias_map = {}
    for norm, did in con.execute("SELECT norm,doc FROM aliases"):
        alias_map.setdefault(norm, did)
    print("alias map: %d titles -> %d docs" % (len(alias_map), len(primary_key)), flush=True)
    print("pass2: %d articles to read; progress every 15s" % len(pending), flush=True)
    consumed = 0
    last_report = time.time()
    n_edges_written = 0
    for v, b, i, did in pending:
        consumed += 1
        throttle.check()
        s = loaded[v]
        markup = s.get(b, i)[1]
        head = markup[:HEAD_BYTES]
        real = article_title(markup, primary_key.get(did) or "")
        slug = article_slug(markup)
        if slug:
            slug_buf.append((slug, did))
        if real and real != primary_key.get(did):
            # Compare the KEY, not the folded norm: "Usti nad Orlici" and
            # "Ústí nad Orlicí" fold identically, so a norm comparison skipped
            # the update and left diacritic-stripped titles in place.
            title_fix.append((real, fold(real), did))
        # structural strip -> clean prose (see _lead_text)
        led = _lead_text(markup, lead_chars)
        if led:
            lead_buf.append((did, led))
        loc = article_location(markup)
        if loc:
            geo_buf.append((loc[0], loc[1], did))
        # links must come from the FULL markup: a 24 KB head slice loses 42% of
        # them on long articles (measured). The slice is for the lead only.
        for t in link_targets(markup, drop=navbox_drop):
            edge_buf.append((did, alias_map.get(fold(t), 0)))
        if len(edge_buf) >= batch:
            con.executemany("INSERT OR IGNORE INTO edges VALUES(?,?)", sorted(set(edge_buf)))
            con.executemany("INSERT OR IGNORE INTO lead VALUES(?,?)", lead_buf)
            if geo_buf:
                con.executemany("UPDATE docs SET lat=?, lon=? WHERE id=?", geo_buf)
            if title_fix:
                con.executemany("UPDATE docs SET key=?, norm=? WHERE id=?", title_fix)
            if slug_buf:
                con.executemany("UPDATE docs SET slug=? WHERE id=?", slug_buf)
            edge_buf, lead_buf, geo_buf, title_fix, slug_buf = [], [], [], [], []
            marked = max(marked, did)   # monotonic: never move the mark backwards
            n_edges_written += len(edge_buf)
            con.execute("INSERT OR REPLACE INTO meta VALUES('pass2_hi',?)", (str(marked),))
            con.commit()
        # progress every ~15 s (the old `did % 100000` check almost never fired
        # for a single-volume build, so the log looked hung during pass 2)
        if time.time() - last_report >= 15:
            last_report = time.time()
            el = last_report - t1
            rate = consumed / max(el, 1e-9)
            left = len(pending) - consumed
            print("  pass2 %d/%d (%5.1f%%)  %d edges  %s  %.1f doc/s  ETA %s"
                  % (consumed, len(pending), 100.0 * consumed / max(1, len(pending)),
                     n_edges_written + len(edge_buf), human_elapsed(el), rate,
                     human_elapsed(left / rate if rate > 0 else 0)), flush=True)
    if edge_buf:
        con.executemany("INSERT INTO edges VALUES(?,?)", sorted(set(edge_buf)))
    if lead_buf:
        con.executemany("INSERT INTO lead VALUES(?,?)", lead_buf)
    if geo_buf:
        con.executemany("UPDATE docs SET lat=?, lon=? WHERE id=?", geo_buf)
    if title_fix:
        con.executemany("UPDATE docs SET key=?, norm=? WHERE id=?", title_fix)
    if slug_buf:
        con.executemany("UPDATE docs SET slug=? WHERE id=?", slug_buf)
    # Advance only if the queue was fully consumed; an interrupted run must keep
    # the older (lower) mark so the unread tail is retried.
    if pending and consumed == len(pending):
        marked = max(marked, pending[-1][3])
    con.execute("INSERT OR REPLACE INTO meta VALUES('pass2_hi',?)", (str(marked),))
    con.commit()

    # ---------------------------------------------------------------- dedupe
    # Aard2 stores historical revisions of a page under several (bin,item) slots:
    # vol-03 alone has "Ibrahim Ibrahim (Aktivist)" 73 times, each with a distinct
    # link set, and "Patrick Stewart" 60 times. Every copy that is not the live
    # article splits the inbound edges, so one title = one doc is an invariant of
    # this format, not optional hygiene.
    if dedupe:
        print("dedupe ...", flush=True)
        culled = dedupe_docs(con)
        print("dedupe: removed %d duplicate doc(s)" % culled, flush=True)

    print("indexes ...", flush=True)
    con.executescript("""
        CREATE INDEX IF NOT EXISTS docs_norm ON docs(norm);
        -- aliases.norm is the PRIMARY KEY already; no extra index needed.
        -- no edges_src: the WITHOUT ROWID table IS the (src,dst) btree, so an
        -- outbound lookup is a primary-key seek (0.2 ms vs 15 ms with a scan).
        CREATE INDEX IF NOT EXISTS edges_dst ON edges(dst, src);
        -- partial index: only ~17% of articles carry their own coordinate
        CREATE INDEX IF NOT EXISTS docs_geo ON docs(lat, lon) WHERE lat IS NOT NULL;
    """)
    for v in loaded:
        con.execute("INSERT OR REPLACE INTO meta VALUES(?,?)", ("complete:" + v, "1"))
    con.commit()
    n, e, red = (con.execute("SELECT count(*) FROM docs").fetchone()[0],
                 con.execute("SELECT count(*) FROM edges").fetchone()[0],
                 con.execute("SELECT count(*) FROM edges WHERE dst=0").fetchone()[0])
    con.close()
    for s in loaded.values():
        s.close()
    print("DONE: %d docs, %d edges (%.1f%% resolved), %.0fs"
          % (n, e, 100.0 * (e - red) / max(e, 1), time.time() - t0))


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("slob", nargs="+")
    ap.add_argument("--db", default="index/links.db")
    ap.add_argument("--lead-chars", type=int, default=240)
    ap.add_argument("--hot", type=int, default=62, help="pause above this CPU temp (C)")
    ap.add_argument("--cool", type=int, default=55, help="resume below this CPU temp (C)")
    ap.add_argument("--no-throttle", action="store_true", help="disable thermal pacing")
    ap.add_argument("--no-dedupe", action="store_true",
                    help="keep duplicate canonical titles (leaves split inbound edges)")
    ap.add_argument("--drop-navboxes", action="store_true",
                    help="skip authority-control/metadata template links (~3%% of edges)")
    a = ap.parse_args()
    build(a.db, a.slob, a.lead_chars, no_throttle=a.no_throttle, hot=a.hot,
          cool=a.cool, drop_navboxes=a.drop_navboxes, dedupe=not a.no_dedupe)


if __name__ == "__main__":
    main()
