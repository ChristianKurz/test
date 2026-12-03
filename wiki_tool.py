#!/usr/bin/env python3
"""Agent-facing interface to the links index, tuned for small local models.

Every command prints plain text with ready-to-copy markdown links, no JSON,
few tokens:
  python3 wiki_tool.py search "Reutlingen"      # title hits
  python3 wiki_tool.py map    "Reutlingen"      # its neighbourhood
  python3 wiki_tool.py read   "Reutlingen"      # first paragraph
  python3 wiki_tool.py near   "Reutlingen"      # geographically close articles

Design notes for an 8B model:
- titles are cheap for a model to produce, so `search` exists mainly to confirm
  spelling; `map` is the interesting call.
- every title is printed as [Title](url) so the model can copy a working
  citation instead of inventing one. That is why there is no --plain default.
- `map` puts reciprocally-linked neighbours first (they are the tighter concept
  association) and caps the list so one call stays inside a small context.
- `map` also drops edges the article text never mentions (navboxes, "Liste der
  Städte" boxes, authority control) and orders the rest by where they are first
  mentioned, so the list reads like the article instead of like the alphabet.
- output length is bounded by --limit and --chars; nothing dumps a whole article.
"""
import argparse
import math
import os
import sqlite3
import sys
import unicodedata

DB = os.environ.get("LINKS_DB", os.path.expanduser("~/de/links.db"))

# Infobox / authority-control labels: every article has them, so they carry no
# information about *this* article. Dropped from `map` only.
NOISE = {
    "virtual international authority file", "gemeinsame normdatei",
    "library of congress control number", "deutsche nationalbibliothek",
    "höhe über dem meeresspiegel", "geographische koordinaten",
    "bevölkerungsdichte", "katasterfläche", "zeitzone",
    "amtlicher gemeindeschlüssel", "kfz-kennzeichen (deutschland)",
    "gemeinde (deutschland)", "postleitzahl", "vorwahl (telefon)",
    "wappen", "stadt", "kernstadt", "website", "land (deutschland)",
    "regierungsbezirk", "landkreis", "großstadt", "kreisstadt",
    "oberbürgermeister", "normalhöhennull", "world geodetic system 1984",
}


def connect(db=None):
    con = sqlite3.connect("file:%s?mode=ro" % os.path.abspath(db or DB), uri=True)
    con.execute("PRAGMA cache_size=-16384")
    return con


def fold(s):
    s = unicodedata.normalize("NFKD", s)
    s = "".join(c for c in s if not unicodedata.combining(c))
    return " ".join(s.casefold().split())


NOISE = {fold(x) for x in NOISE}


def url(key, lang="de", slug=None):
    """The article URL.

    `slug` is the page's own slug from the dump (docs.slug). When it is there it
    wins: re-quoting the title is what made ``Tübingen`` become
    ``T%C3%BCbingen`` and 404, because the live page is at the literal form.
    Without a slug we fall back to quoting, which is right for titles that never
    differed (``Reutlingen``, ``Bundesstraße 312``).
    """
    if slug:
        slug = slug.replace(" ", "_")
    else:
        from urllib.parse import quote
        slug = quote(key.replace(" ", "_"), safe="/:()',!")
    return "https://%s.wikipedia.org/wiki/%s" % (lang, slug)


def link(key, lang="de", slug=None):
    return "[%s](%s)" % (key, url(key, lang, slug))


def doc_link(con, did, key, lang):
    """link() for a doc id, using its stored slug when the column exists."""
    try:
        row = con.execute("SELECT slug FROM docs WHERE id=?", (did,)).fetchone()
    except sqlite3.OperationalError:      # pre-slug database
        row = None
    return link(key, lang, row[0] if row else None)


def lang_of(vol):
    return "de" if str(vol).startswith("de") else "en"


def inbound(con, did):
    return con.execute("SELECT count(*) FROM edges WHERE dst=?", (did,)).fetchone()[0]


def outbound(con, did):
    return con.execute("SELECT count(*) FROM edges WHERE src=?", (did,)).fetchone()[0]


def resolve(con, title):
    """Title -> (id, key, vol).

    Diacritics-insensitive `norm` collides distinct pages (``Berlín`` BKL vs
    ``Berlin``, ``Berlín`` absorbed 112k inbound edges because the alias table
    picks one row per norm).  So an EXACT key match always wins: if the caller
    asked for ``Berlin``, they get the page titled ``Berlin``, never the
    disambiguation page that merely folds to the same norm.

    Only when no exact key exists does the old heuristic apply: among equal
    norms, the row with the most outgoing links is the real article (a BKL has
    a handful, the capital has ~1500).
    """
    qf = fold(title)
    rows = con.execute("SELECT id,key,vol FROM docs WHERE norm=? LIMIT 8", (qf,)).fetchall()
    if not rows:
        rows = con.execute(
            "SELECT id,key,vol FROM docs WHERE norm>=? AND norm<? "
            "ORDER BY length(norm), id LIMIT 8",
            (qf, qf + "\U0010ffff")).fetchall()
    if len(rows) > 1:
        exact = [r for r in rows if r[1] == title]
        if len(exact) == 1:
            return exact[0]
        if exact:
            rows = exact          # several identical keys: pick by weight below
        else:
            # no exact title: prefer a row that differs only in case/spacing
            tight = [r for r in rows if fold(r[1]) == qf and r[1].lower() == title.lower()]
            if tight:
                rows = tight
        rows = sorted(rows, key=lambda r: -outbound(con, r[0]))
    return rows[0] if rows else None


def cmd_search(con, q, limit, **_):
    qf = fold(q)
    rows = con.execute(
        "SELECT id,key,vol FROM docs WHERE norm>=? AND norm<? ORDER BY norm LIMIT ?",
        (qf, qf + "\U0010ffff", limit)).fetchall()
    if not rows and qf:
        # fall back to a substring scan over the title index (bounded)
        rows = con.execute(
            "SELECT id,key,vol FROM docs WHERE norm LIKE ? ORDER BY length(norm) LIMIT ?",
            ("%" + qf + "%", limit)).fetchall()
    if not rows:
        print("no article matches %r" % q)
        return 1
    # exact title first, then case-only variants, then the rest — same reason as
    # resolve(): a prefix scan returns `Berlín` before `Berlin`.
    def rank(r):
        k = r[1]          # rows are (id, key, vol)
        if k == q:
            return (0, len(k))
        if k.lower() == q.lower():
            return (1, len(k))
        return (2, len(k))
    rows.sort(key=rank)
    print("%d title(s) matching %r:" % (len(rows), q))
    for d, k, v in rows:
        print("-", doc_link(con, d, k, lang_of(v)))
    return 0


def _article_text(vol, b, i, max_chars=400_000):
    """Full article text from the .slob, or None when the dump is not mounted."""
    try:
        import wiki
        return wiki.article_text(vol, b, i, max_chars)
    except Exception:
        return None


def cmd_map(con, q, limit, radius=0.0, **_):
    r = resolve(con, q)
    if not r:
        print("no article named %r" % q)
        return 1
    did, key, vol = r
    lg = lang_of(vol)
    b, i = con.execute("SELECT bin, item FROM docs WHERE id=?", (did,)).fetchone()
    text = _article_text(vol, b, i)
    # everything from the first footnote marker on is references + navboxes
    cut = len(text) if text else 0
    if text:
        m = text.find("\n ↑")
        if m > len(text) * 0.5:
            cut = m
    out = con.execute(
        "SELECT d.id, d.key, d.norm, d.vol "
        "FROM edges e JOIN docs d ON d.id = e.dst WHERE e.src = ?", (did,)).fetchall()
    back = {d for (d,) in con.execute("SELECT src FROM edges WHERE dst=?", (did,))}
    rows = []
    for d, k, nm, v in out:
        if d == did or nm in NOISE or "begriffsklarung" in nm:
            continue
        pos = -1
        if text is not None:
            pos = text.find(k)
            if pos < 0:  # "Bundesstraße 312" is often written "B 312"
                pos = text.find(k.split(" (")[0])
            if pos < 0 or pos > cut:
                continue  # never mentioned in the prose: navbox / footer edge
        rows.append((pos, d in back, d, k, nm))
    # one row per real article (see resolve); keep the version with the most
    # outgoing links, i.e. the article rather than its disambiguation page
    best = {}
    for pos, mut, d, k, nm in rows:
        cur = best.get(nm)
        if cur is None:
            best[nm] = (pos, mut, d, k)
        else:
            if outbound(con, d) > outbound(con, cur[2]):
                best[nm] = (pos, mut or cur[1], d, k)
    rows = list(best.values())
    recip = sorted((x for x in rows if x[1]), key=lambda x: (x[0], x[3]))
    oneway = sorted((x for x in rows if not x[1]), key=lambda x: (x[0], x[3]))
    print("%s — %d article(s) link here, it links to %d, %d link both ways"
          % (doc_link(con, did, key, lg), len(back), len(rows), len(recip)))
    if recip:
        print("links both ways (in the order the article mentions them):")
        for _, _, d, k in recip[:limit]:
            print("  = %s" % doc_link(con, d, k, lg))
    if oneway:
        print("mentioned in the article too:")
        for _, _, d, k in oneway[:limit]:
            print("  > %s" % doc_link(con, d, k, lg))
    if not rows and text is None:
        print("(no article text available — set SLOB_DIR to filter navbox links)")
    if radius > 0:
        _near(con, did, key, lg, limit, radius, indent="  ")
    return 0


def _near(con, did, key, lg, limit, radius, indent=""):
    la, lo = con.execute("SELECT lat, lon FROM docs WHERE id=?", (did,)).fetchone()
    if la is None:
        return
    dlat = radius / 111.0
    dlon = radius / max(1e-6, 111.0 * abs(math.cos(math.radians(la))))
    rows = con.execute(
        "SELECT id, key, vol, lat, lon FROM docs WHERE lat BETWEEN ? AND ? "
        "AND lon BETWEEN ? AND ? AND id<>?",
        (la - dlat, la + dlat, lo - dlon, lo + dlon, did)).fetchall()
    found = []
    for d, k, v, la2, lo2 in rows:
        p1, p2 = math.radians(la), math.radians(la2)
        dp, dl = p2 - p1, math.radians(lo2 - lo)
        a = math.sin(dp / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
        km = 6371.0 * 2 * math.asin(math.sqrt(a))
        if km <= radius:
            found.append((km, d, k, v))    # keep the id: doc_link needs it
    found.sort()
    if found:
        print("places within %.0f km:" % radius)
        for km, d, k, v in found[:limit]:
            print("%s%5.1f km  %s" % (indent, km, doc_link(con, d, k, lang_of(v))))


def cmd_near(con, q, limit, radius, **_):
    # radius=0 from `map` means "do not look around"
    r = resolve(con, q)
    if not r:
        print("no article named %r" % q)
        return 1
    did, key, vol = r
    la = con.execute("SELECT lat FROM docs WHERE id=?", (did,)).fetchone()[0]
    if la is None:
        print("%s has no coordinate in the index (some articles are missing theirs)" % key)
        return 1
    _near(con, did, key, lang_of(vol), limit, radius)
    return 0


def cmd_read(con, q, chars, **_):
    r = resolve(con, q)
    if not r:
        print("no article named %r" % q)
        return 1
    did, key, vol = r
    lg = lang_of(vol)
    row = con.execute("SELECT text FROM lead WHERE doc=?", (did,)).fetchone()
    print("== %s" % doc_link(con, did, key, lg))
    print((row[0][:chars] if row else "(no lead text)"))
    print("\nQuelle (diesen Link ans Ende der Antwort setzen): %s"
          % doc_link(con, did, key, lg))
    return 0


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--db", default=None, help="links db (default $LINKS_DB or ~/de/links.db)")
    ap.add_argument("cmd", choices=["search", "map", "read", "near"])
    ap.add_argument("arg")
    ap.add_argument("--limit", type=int, default=10)
    ap.add_argument("--chars", type=int, default=600)
    ap.add_argument("--radius", type=float, default=15.0)
    a = ap.parse_args()
    con = connect(a.db)
    fn = {"search": cmd_search, "map": cmd_map, "read": cmd_read, "near": cmd_near}[a.cmd]
    return fn(con, a.arg, limit=a.limit, chars=a.chars, radius=a.radius)


if __name__ == "__main__":
    sys.exit(main())
