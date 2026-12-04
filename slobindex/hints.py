"""Hit-list facts: disambiguation, redirects, see_also, hatnote, loanword."""
import os
import re
import sqlite3

from . import core as _core
from .core import (
    INDEX_DIR,
    _links_db,
    article_text,
    dbs,
    fold,
    wiki_url,
)

# Per-language cache directory for the disambiguation set (index/cache/<lang>.sqlite).
_CACHE = os.path.join(INDEX_DIR, "cache")


def _cache_dir():
    try:
        os.makedirs(_CACHE, exist_ok=True)
    except OSError:
        return None
    return _CACHE


def _cache_db(lg):
    """Per-language memo store: index/cache/<lg>.sqlite (one file, not thousands of JSONs)."""
    d = _cache_dir()
    if not d:
        return None
    try:
        con = sqlite3.connect(os.path.join(d, "%s.sqlite" % (lg or "xx")), timeout=30)
        con.execute("PRAGMA journal_mode=WAL")
        con.execute("CREATE TABLE IF NOT EXISTS meta(key TEXT PRIMARY KEY, value TEXT)")
        con.execute("CREATE TABLE IF NOT EXISTS bkl(title TEXT PRIMARY KEY)")
        con.commit()
        return con
    except sqlite3.Error:
        return None


def _cheap_bkl_from_articles(con, limit=400):
    """Disambiguation pages, found without a full scan.

    A BKL page ends with "Dies ist eine Begriffsklärungsseite …". In a unified corpus
    the text lives in `articles.md` (zstd), so this checks the titles that look like
    BKL stubs first (the "(Begriffsklärung)" suffix is handled in hints() by the title
    rule) and then a bounded sample, instead of decompressing millions of articles.
    """
    out = set()
    try:
        rows = con.execute(
            "SELECT key, md FROM articles WHERE key LIKE '%(%' LIMIT ?", (limit,)
        ).fetchall()
    except sqlite3.OperationalError:
        return out
    d = _core._DCTX.get(id(con))
    if d is None:
        d = _core._decompress  # returns str, handled below
    for key, blob in rows:
        try:
            text = _core._decompress(con, blob)
        except Exception:
            continue
        if re.search(r"Begriffsklärungsseite|Titel dieses Artikels ist mehrdeutig", text):
            out.add(key)
    return out


def _tail_scan(con, batch=200_000):
    """Recover BKL pages whose footer was cut off by the 900-char `fts.text` cap.

    Yields titles in batches so the caller can commit progress: reading 2.7 M candidates
    out of the slob takes ~2.5 h on this phone, which is fine as a one-time build but not
    as something a single call has to survive.
    """
    last = 0
    while True:
        rows = con.execute(
            "SELECT rowid, key, vol, bin, item FROM fts WHERE length(text) >= 899 AND rowid > ? "
            "ORDER BY rowid LIMIT ?",
            (last, batch),
        ).fetchall()
        if not rows:
            return
        caught = []
        for rowid, key, vol, bin, item in rows:
            tail = article_text(vol, bin, item, 1800)[-800:]
            if "Begriffsklärungsseite" in tail or "Titel dieses Artikels ist mehrdeutig" in tail:
                caught.append(key)
        last = rows[-1][0]
        yield caught


_BKL_MEMO = {}  # lang -> set of BKL titles, so one process loads it once


def _bkl_cache(con, lg):
    """Set of BKL titles for a language; `index/cache/<lg>.sqlite` makes it a set lookup.

    Two passes, both one-time per language:
      1. cheap  — footers visible in the 900-char `fts.text`
      2. tail   — slob tail of the truncated, title-first pages (see _tail_scan)
    """
    global _BKL_MEMO
    if lg in _BKL_MEMO:
        return _BKL_MEMO[lg]
    cache = _cache_db(lg)
    titles = set()
    if cache is None:
        return _cheap_bkl_from_articles(con)

    if cache.execute("SELECT 1 FROM meta WHERE key='bkl_tail'").fetchone():
        _BKL_MEMO[lg] = {r[0] for r in cache.execute("SELECT title FROM bkl")}
        return _BKL_MEMO[lg]

    titles = {r[0] for r in cache.execute("SELECT title FROM bkl")}
    if not cache.execute("SELECT 1 FROM meta WHERE key='bkl_cheap'").fetchone():
        fresh = _cheap_bkl_from_articles(con)
        fresh -= titles
        if fresh:
            cache.executemany("INSERT OR IGNORE INTO bkl VALUES(?)", [(t,) for t in fresh])
        cache.execute("INSERT OR REPLACE INTO meta VALUES('bkl_cheap','1')")
        cache.commit()
        titles |= fresh

    # The tail scan is a one-time build (`wiki.py build-bkl`), not something a search waits
    # for: until it has run, the cheap set is used and long BKL pages are caught by the
    # per-call footer check in hints().
    _BKL_MEMO[lg] = titles
    return titles


def _redirect_targets(con, title, lg):
    """Titles that redirect to `title`, from the link graph's alias table.

    `aliases(norm, doc, key)` maps every surface form (redirects included) to its article,
    so one article's redirects are its alias rows: one indexed query instead of the old
    full-text scan for definition formulas.
    """
    ldb = _links_db(lg)
    if not ldb:
        return []
    try:
        lc = sqlite3.connect("file:%s?mode=ro" % ldb, uri=True)
        doc = lc.execute("SELECT id FROM docs WHERE key=? COLLATE NOCASE LIMIT 1", (title,)).fetchone()
        rows = (
            lc.execute(
                "SELECT key FROM aliases WHERE doc=? ORDER BY length(key) LIMIT 12",
                (doc[0],),
            ).fetchall()
            if doc
            else []
        )
        lc.close()
    except sqlite3.Error:
        return []
    return [{"title": k, "why": "redirect"} for (k,) in rows if fold(k) != fold(title)]


# Titles that announce a disambiguation page in the title itself. Most wikis use a
# parenthetical suffix; the check is a title match, so it is free and needs no index.
DAB_SUFFIX = re.compile(
    r"\s*\((?:Begriffskl\u00e4rung|Disambiguation|Homonymie|Homonymie|Disambigua|"
    r"Desambiguaci\u00f3n|Doorverwijspagina|Ujednoznacznienie|\u0417\u043d\u0430\u0447\u0435\u043d\u0438\u044f|dab)\)\s*$",
    re.I,
)
# Lead of a disambiguation page: "<Title> steht f\u00fcr:", "is a disambiguation page",
# "kai a significa:". Matched against the lead that hints() reads anyway.
DAB_LEAD = re.compile(
    r":?\s*(?:Dies ist eine Begriffskl\u00e4rungsseite|Titel dieses Artikels ist mehrdeutig|"
    r"this is a disambiguation page|is a disambiguation page|"
    r"est une page d['\u2019]homonymie|es una p\u00e1gina de desambiguaci\u00f3n)",
    re.I,
)


def hints(title, lang=None):
    """Facts the caller needs to judge one hit:

      disambiguation  is this page a stub that only lists other articles?
      see_also        the concrete articles such a page points to
      hatnote         "Dieser Artikel befasst sich mit …" on a primary-topic article
      loanword        the lead's "(englisch …)" note
      redirects       surface forms that redirect here (link graph alias table)

    Decided in three steps, cheapest first: the title suffix, then the lead, and only
    then the built BKL set — which exists for pages that look like articles but are not
    ("Kalibrierung" with a plain title and a disambiguation body).
    """
    qf = fold(title)
    for db, lg in dbs(lang):
        con = sqlite3.connect("file:%s?mode=ro" % db, uri=True)
        r = con.execute("SELECT key, vol, bin, item FROM refs WHERE norm=? LIMIT 1", (qf,)).fetchone()
        if not r:
            con.close()
            continue
        lead = re.sub(r"\s+", " ", article_text(r[1], r[2], r[3], 1200)).strip()
        out = {"title": r[0], "lang": lg, "url": wiki_url(r[0], lg)}

        # 1. the title suffix is free and catches most of them
        disamb = bool(DAB_SUFFIX.search(r[0]))
        # 2. the lead is already read for the hatnote; its phrasing identifies a stub
        if not disamb:
            disamb = bool(DAB_LEAD.search(lead))
        # 3. the built set, only when the page still looks like an ordinary article
        if not disamb and _bkl_cached(lg, r[0]):
            disamb = True
        out["disambiguation"] = disamb

        # "Dieser Artikel befasst sich mit X. Zu weiteren Begriffen …" is a hatnote on a
        # primary-topic article, not a disambiguation page.
        if not disamb:
            m = re.search(r"Dieser Artikel befasst sich mit[^.]*\.", lead[:700])
            if m:
                out["hatnote"] = " ".join(m.group(0).split())[:160]
            redirects = _redirect_targets(con, r[0], lg)
            if redirects:
                out["redirects"] = redirects
            if not re.search(r"[äöüß]", r[0]):
                m = re.search(r"\([^)]*?englisch[^)]*?\)", lead[:600])
                if m:
                    out["loanword"] = m.group(0).strip("()")
        else:
            entries = _see_also(con, r[0], lead)
            if entries:
                out["see_also"] = entries
        con.close()
        return out
    return None


def _bkl_cached(lg, title):
    """Is `title` a disambiguation page according to the built set? Never builds it."""
    global _BKL_MEMO
    memo = _BKL_MEMO.get(lg)
    if memo is None:
        cache = _cache_db(lg)
        if cache is None:
            return False
        try:
            memo = {row[0] for row in cache.execute("SELECT title FROM bkl")}
        except sqlite3.Error:
            memo = set()
        _BKL_MEMO[lg] = memo
    return title in memo


def _see_also(con, title, lead):
    """Concrete articles a disambiguation page points to.

    Primary source is the link graph: a BKL page's out-edges are exactly its entries
    (language-neutral). Falls back to the "<Title> (…)" mentions in its own lead, then to
    the "<Title> (Begriffsklärung)" sibling.
    """
    base = title.split(" (")[0]
    ldb = _links_db(None)
    if ldb:
        try:
            lc = sqlite3.connect("file:%s?mode=ro" % ldb, uri=True)
            doc = lc.execute("SELECT id FROM docs WHERE key=? COLLATE NOCASE LIMIT 1", (base,)).fetchone()
            if doc:
                rows = lc.execute(
                    "SELECT d.key FROM edges e JOIN docs d ON d.id = e.dst WHERE e.src=? "
                    "ORDER BY e.rowid LIMIT 8",
                    (doc[0],),
                ).fetchall()
                lc.close()
                entries = [k for (k,) in rows if k and "Begriffskl" not in k]
                if entries:
                    return entries[:6]
            else:
                lc.close()
        except sqlite3.Error:
            pass
    entries = []
    for m in re.finditer(r"(?:^|\s)(" + re.escape(base) + r"\s*\([^)]{2,40}\))", lead):
        if "Begriffskl" not in m.group(1) and m.group(1) not in entries:
            entries.append(m.group(1).strip())
    if not entries:
        sib = con.execute(
            "SELECT key FROM refs WHERE norm=? LIMIT 1", (fold(base + " (Begriffsklärung)"),)
        ).fetchone()
        if sib:
            entries = [sib[0]]
    return entries[:6]
