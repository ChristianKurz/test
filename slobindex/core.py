"""Search, read and rank over a built slob index — no pi dependency."""
import os
import re
import sqlite3
from typing import TypedDict

import zstandard as zstd

from . import slobread
from .text import fold

# Data lives outside the package so it survives upgrades; override with env for tests.
DATA_DIR = os.path.expanduser(os.environ.get("SLOBINDEX_DATA", "~/pi/slobwiki"))
INDEX_DIR = os.path.join(DATA_DIR, "index")
LINKS_DB = os.environ.get("LINKS_DB", os.path.expanduser("~/de/links.db"))
SLOB_DIR = os.environ.get("SLOB_DIR", "/sdcard/wikipedia")
DIRS = [INDEX_DIR]
WORD = re.compile(r"\w+", re.U)


class Index:
    """One open index: path config plus the process-local caches.

    Caches are per-instance so two Index objects cannot share state.
    """

    __slots__ = ("data_dir", "index_dir", "links_db", "slob_dir", "slobs",
                 "art_cache", "dctx", "embedder", "vi")

    def __init__(self, data_dir=DATA_DIR, links_db=None, slob_dir=None):
        self.data_dir = data_dir
        self.index_dir = os.path.join(data_dir, "index")
        self.links_db = links_db if links_db is not None else LINKS_DB
        self.slob_dir = slob_dir if slob_dir is not None else SLOB_DIR
        self.slobs = {}
        self.art_cache = {}
        self.dctx = {}
        self.embedder = None
        self.vi = None


# The process-wide default, so existing callers keep working without threading an Index
# through every function. `search(..., index=idx)` is available for isolation.
_default = Index()



class Hit(TypedDict, total=False):
    """One ranked article. `total=False`: `url`/`snippet` are added after ranking."""

    title: str
    vol: str
    bin: int
    item: int
    score: float
    why: list[str]
    lang: str | None
    url: str
    snippet: str




def dbs(lang=None, index=None):
    out = []
    for d in [(index or _default).index_dir]:
        if not os.path.isdir(d):
            continue          # no index built yet: report no languages instead of crashing
        for n in sorted(os.listdir(d)):
            if n.endswith(".db") and not n.startswith(".") and n not in ("vec.db",):
                p = os.path.join(d, n)
                if lang and not n.startswith(lang + "."):
                    continue
                out.append((p, lang or n.split(".")[0]))
    return out


_vol_lang = {}


def lang_of_vol(vol):
    # Volume names are "<lang>wiki<dump>-vol-NN" (enwiki20261101-vol-03). Derive the
    # language from the prefix; a `SELECT DISTINCT vol FROM refs` used to scan all
    # 16.5M rows of en.db + de.db (~19s per search) to build a 6-entry map.
    lg = _vol_lang.get(vol)
    if lg:
        return lg
    head = vol.split("wiki", 1)[0].lower() if "wiki" in vol.lower() else ""
    if head in ("en", "de"):
        _vol_lang[vol] = head
        return head
    # Unknown naming: fall back to the DB file that owns the volume, once.
    prefix = vol.split("wiki")[0]
    for db, lg2 in dbs():
        if prefix and os.path.basename(db).startswith(prefix + "."):
            _vol_lang[vol] = lg2
            return lg2
    return "en"


def wiki_url(title, lang="en"):
    from urllib.parse import quote

    return "https://%s.wikipedia.org/wiki/%s" % (lang, quote(title.replace(" ", "_"), safe="/:()',!"))


def slob_for(vol, index=None):
    p = os.path.join(SLOB_DIR, vol + ".slob")
    index = index or _default
    s = index.slobs.get(vol)
    if s is None:
        s = index.slobs[vol] = slobread.Slob(p)
    return s


def available_langs(index=None):
    """Languages that have an index on disk. This is the only fact the caller cannot know."""
    return sorted({lg for _db, lg in dbs(None, index)})


def _probe_words(qf, lang=None, links_db=None):
    """Content words to look up as titles one by one.

    No word lists: a candidate is dropped only when the index itself shows the word is a
    tool of language rather than a topic (see _is_gloss). Punctuation is stripped so a
    trailing "?" cannot block a title match. Works the same in every language.
    """
    out = []
    for w in (re.sub(r"^[\W_]+|[\W_]+$", "", x) for x in qf.split()):
        if len(w) < 3 or _is_gloss(w, lang, links_db):
            continue
        out.append(w)
    return out


def _lead_text(con, key, links_db):
    """First ~160 chars of an article lead, from the link graph's `lead` table."""
    if not links_db or not os.path.exists(links_db):
        return ""
    try:
        lc = sqlite3.connect("file:%s?mode=ro" % links_db, uri=True)
        # `refs.key` keeps the article's capitalisation ("Man"); match the title case-insensitively.
        doc = lc.execute("SELECT id FROM docs WHERE key=? COLLATE NOCASE LIMIT 1", (key,)).fetchone()
        row = lc.execute("SELECT text FROM lead WHERE doc=? LIMIT 1", (doc[0],)).fetchone() if doc else None
        lc.close()
    except sqlite3.Error:
        return ""
    return re.sub(r"\s+", " ", (row[0] or ""))[:200] if row else ""


def _is_gloss(w, lang, links_db=None):
    """True when the article called `w` is about the *word* `w`, not about its topic.

    Language-neutral rule: a dictionary-style article begins with its own title
    ("man steht für:", "the steht für", "was ist ein…" does not) — i.e. the lead starts
    with the title and then names a class of thing (part of speech, "steht für",
    "peut désigner", "may refer to"). Subject articles ("Katze", "Tiger") never do this.
    """
    head = _lead_text(None, w, links_db).casefold()
    if not head:
        return False
    wl = w.casefold()
    if not re.match(r"^[\W_]{0,3}" + re.escape(wl) + r"\b", head):
        return False
    rest = head[len(wl):][:100]
    return bool(
        re.search(
            r"\b(steht für|bezeichnet|ist der name|ist eine (stadt|person)|grammatik|pronomen|substantiv|"
            r"partikel|refers to|may refer|is a word|is the word|stands for|"
            r"peut désigner|désigne|se refiere|puede referirse|si riferisce|kan verwijzen)",
            rest,
        )
    )


def _title_hits(con, qf, limit=40, lang=None, index=None):
    out = []
    if not qf:
        return out
    keys = [qf]
    # A multi-word question ("Wie unterscheidet man A von B?") is never itself a title, and
    # a prefix scan on it matches nothing, so such queries used to fall back to vectors/BM25
    # alone and return lookalikes. Look the content words up individually as well: the real
    # articles (A and B) then surface instead of substrings of them.
    words = _probe_words(qf, lang, _links_db(lang, index))
    if len(qf.split()) > 1 and words:
        keys.extend(words[:4])
    # A shared normalized key can hold several titles ("TIGER" the data format and "Tiger"
    # the animal). Keep them all, exact-case first — row order must not decide.
    seen = set()
    for k in keys:
        rows = con.execute(
            "SELECT norm,key,vol,bin,item FROM refs WHERE norm=? ORDER BY key LIMIT 20", (k,)
        ).fetchall()
        # A plain title match ("Tiger", "Kalkstandard") outranks an acronym of the same
        # letters ("TIGER", "MAN"); the ranker still sees all of them.
        def _title_rank(r, key=k):  # bind: the closure must not follow the loop variable
            if r[1].casefold() == key:
                return 0
            if r[1].lower() == key:
                return 1
            return 2

        rows.sort(key=_title_rank)
        for norm, key, vol, b, i in rows:
            if key in seen:
                continue
            seen.add(key)
            out.append(("exact", key, vol, b, i, 0))
    for norm, key, vol, b, i in con.execute(
        "SELECT norm,key,vol,bin,item FROM refs WHERE norm>=? AND norm<? ORDER BY length(norm) LIMIT ?",
        (qf, qf + "\U0010ffff", limit),
    ):
        out.append(("prefix", key, vol, b, i, 0))
    return out


def _bm25_hits(con, terms, limit=40):
    if not terms:
        return []
    match = " OR ".join('"%s"' % t for t in terms[:12])
    try:
        if _has_art(con):
            # contentless fts: it stores terms, not rows — the title/address come from
            # the text table via rowid, and bm25 is the only column it can give.
            tbl = _text_table(con)
            rows = con.execute(
                "SELECT a.key, a.vol, a.bin, a.item, bm25(fts, 1.0) FROM fts "
                "JOIN %s a ON a.rowid = fts.rowid WHERE fts MATCH ? ORDER BY bm25(fts, 1.0) LIMIT ?" % tbl,
                (match, limit),
            ).fetchall()
        else:
            rows = con.execute(
                "SELECT key,vol,bin,item,bm25(fts, 12.0, 0.0, 0.0, 0.0, 1.0) FROM fts "
                "WHERE fts MATCH ? ORDER BY 5 LIMIT ?",
                (match, limit),
            ).fetchall()
    except sqlite3.OperationalError:
        return []
    return [("text", k, v, b, i, s) for k, v, b, i, s in rows]




def _decompress(con, blob, index=None):
    """zstd(markdown) -> markdown, using the dictionary stored in the same file."""
    index = index or _default
    key = id(con)
    d = index.dctx.get(key)
    if d is None:
        row = con.execute("SELECT data FROM dict LIMIT 1").fetchone()
        d = zstd.ZstdDecompressor(dict_data=zstd.ZstdCompressionDict(row[0])) if row else \
            zstd.ZstdDecompressor()
        index.dctx[key] = d
    try:
        return d.decompress(blob, max_output_size=16 << 20).decode("utf-8", "replace")
    except Exception:
        return ""


def _has_art(con, index=None):
    """Does this index carry a text table we can join for snippets?

    Two layouts are supported: `unified` (articles, the one-pass build) and the older
    `art` shadow table. Both pair with a contentless fts, so the join is the same.
    """
    index = index or _default
    key = id(con)
    if key not in index.art_cache:
        for probe in ("SELECT 1 FROM articles LIMIT 1", "SELECT 1 FROM art LIMIT 1"):
            try:
                con.execute(probe).fetchone()
                index.art_cache[key] = True
                break
            except sqlite3.OperationalError:
                continue
        else:
            index.art_cache[key] = False
    return index.art_cache[key]


def _text_table(con):
    """Name of the table holding article text, for snippets and hints."""
    try:
        con.execute("SELECT 1 FROM articles LIMIT 1").fetchone()
        return "articles"
    except sqlite3.OperationalError:
        return "art"


def _seg_dctx(con, index=None):
    """Decompressor for solid segments, built once per connection from the dict."""
    index = index or _default
    key = ("seg", id(con))
    d = index.dctx.get(key)
    if d is None:
        row = con.execute("SELECT data FROM dict LIMIT 1").fetchone()
        d = zstd.ZstdDecompressor(
            dict_data=zstd.ZstdCompressionDict(row[0]) if row else None,
            max_window_size=2**31 - 1,
        )
        index.dctx[key] = d
    return d


def _snippet(con, title, query, width=420, index=None):
    """Snippet for a hit, from the shadow table (no slob read, no page XML).

    The index keeps `art(key, snippet)` next to a contentless `fts`: the FTS5 table stores
    terms only, and the readable text comes from one indexed lookup. Falls back to the
    slob for indexes built before the shadow table existed.
    """
    try:
        tbl = _text_table(con)
        if tbl == "articles":
            md = _corpus_md(con, title, index)
            row = (md,)
        else:
            row = con.execute("SELECT snippet FROM art WHERE key=? LIMIT 1", (title,)).fetchone()
    except sqlite3.OperationalError:
        row = None
    if row and row[0]:
        text = row[0]
        terms = {t.casefold() for t in WORD.findall(query or "") if len(t) > 2}
        if terms:
            low = text.casefold()
            at = min((low.find(t) for t in terms if low.find(t) >= 0), default=0)
            start = max(0, at - width // 3)
            cut = text[start : start + width].strip()
            return ("…" if start else "") + cut + ("…" if len(text) > start + width else "")
        return text[:width]
    return None


RRF_K = 20.0
W_TITLE_EXACT = 4.0
W_TITLE_PREFIX = 1.6
W_BM25 = 1.0
W_VEC = 1.2
OTHER_LANG = 0.55


def _query_vector(q, index=None):
    index = index or _default
    try:
        embedder = index.embedder
        if embedder is None:
            from .m2v import Embedder

            embedder = index.embedder = Embedder(os.path.join(index.data_dir, "model"))
        return embedder.encode(q)
    except Exception:
        return None


def search(q, lang=None, n=8, with_snippets=True, use_vectors=True, index=None):
    """Rank articles for `q`.

    `lang` is the caller's decision (the model knows the query language better than any
    stopword table): pass it and only that index is searched, prefer it and the rest are
    kept as a fallback. With no `lang` every index is searched equally and the ranker
    decides — nothing here guesses.
    """
    q = q.strip()
    if not q:
        return []
    qf = fold(q)
    terms = WORD.findall(q)
    have = available_langs(index)
    missing = bool(lang and lang not in have)
    if missing:
        return []  # the CLI/extension report it with the list of available languages
    prefer = lang
    hits: dict[tuple, Hit] = {}

    def add(key, vol, b, i, weight, why, lg=None):
        h = hits.get((vol, b, i))
        if h is None:
            h = hits[(vol, b, i)] = Hit(
                title=key, vol=vol, bin=b, item=i, score=0.0, why=[], lang=lg
            )
        h["score"] += weight
        if why not in h["why"]:
            h["why"].append(why)

    # An explicit lang means "this index only": dbs(lang) already filters.
    for db, lg in dbs(lang, index):
        con = sqlite3.connect("file:%s?mode=ro" % db, uri=True)
        pen = 1.0 if (prefer is None or lg == prefer) else OTHER_LANG
        for kind, key, vol, b, i, _s in _title_hits(con, qf, lang=lg, index=index):
            rank = 0
            w = (W_TITLE_EXACT if kind == "exact" else W_TITLE_PREFIX) * pen / (RRF_K + rank)
            add(key, vol, b, i, w, "title-" + kind, lg)
        for rank, (kind, key, vol, b, i, _s) in enumerate(_bm25_hits(con, terms)):
            add(key, vol, b, i, W_BM25 * pen / (RRF_K + rank), "bm25", lg)
        con.close()

    if use_vectors:
        vi = _vec_index(index)
        if vi is not None:
            qv = _query_vector(q, index)
            if qv is not None:
                for rank, r in enumerate(vi.search(qv, lang=None, n=40)):
                    lg = vi._lang_of(r["vol"])
                    pen = 1.0 if (prefer is None or lg == prefer) else OTHER_LANG
                    add(r["key"], r["vol"], r["bin"], r["item"], W_VEC * pen / (RRF_K + rank), "vec", lg)

    # One article indexed in several volumes shows up as several rows with the same title.
    # Collapse them, keeping the best-scoring row, so a 5-hit list is five distinct articles.
    merged = {}
    for h in hits.values():
        cur = merged.get(h["title"])
        if cur is None or h["score"] > cur["score"]:
            merged[h["title"]] = h
    ranked = sorted(merged.values(), key=lambda h: -h["score"])[:n]
    for h in ranked:
        h.pop("lang", None)
        h["url"] = wiki_url(h["title"], lang_of_vol(h["vol"]))
    if with_snippets:
        # One connection per language for the shadow-table lookup.
        cons = {}
        for h in ranked:
            lg = lang_of_vol(h["vol"])
            if lg not in cons:
                cons[lg] = sqlite3.connect("file:%s?mode=ro" % os.path.join((index or _default).index_dir, "%s.db" % lg), uri=True)
            h["snippet"] = _snippet(cons[lg], h["title"], q, 420, index)
            if h["snippet"] is None:
                h["snippet"] = best_snippet(h["vol"], h["bin"], h["item"], q, 420)
        for c in cons.values():
            c.close()
            h["score"] = round(h["score"], 3)
    return ranked


def _vec_index(index=None):
    index = index or _default
    if index.vi is None:
        try:
            from . import vector

            v = vector.VecIndex()
            index.vi = v if v.ok and v.files else False
        except Exception:
            index.vi = False
    return index.vi or None


def article_text(vol, b, i, max_chars=8000):
    import html as _html

    s = slob_for(vol)
    try:
        ct, markup = s.get(b, i)
    except Exception as e:  # noqa
        return ""
    t = re.sub(r"<details id=\"a2-article-header\".*?</details>", " ", markup, count=1, flags=re.S)
    t = re.sub(r"<(script|style)\b.*?</\1>", " ", t, flags=re.S | re.I)
    t = re.sub(r"<br\s*/?>", "\n", t, flags=re.I)
    t = re.sub(r"</(p|div|li|h[1-6]|tr|table|dd|dt)>", "\n", t, flags=re.I)
    t = re.sub(r"<[^>]*>", " ", t)
    t = _html.unescape(t).replace("\xa0", " ")
    t = re.sub(r"[ \t]+", " ", t)
    t = re.sub(r"\n\s*\n\s*\n+", "\n\n", t).strip()
    t = re.sub(r"\[\d+\]", "", t)
    return t[:max_chars]


def best_snippet(vol, b, i, q, width=420):
    txt = article_text(vol, b, i, max_chars=20000)
    if not txt:
        return ""
    terms = {t.casefold() for t in WORD.findall(q) if len(t) > 2}
    paras = [p.strip() for p in txt.split("\n") if len(p.strip()) > 40]
    if not terms or not paras:
        return txt[:width]
    best, best_score, _pos = "", -1, 0
    for idx, p in enumerate(paras[:60]):
        low = p.casefold()
        sc = sum(low.count(t) for t in terms) - idx * 0.15
        if sc > best_score:
            best, best_score = p, sc
    if not best:
        best = paras[0]
    if len(best) > width:
        low = best.casefold()
        at = min(
            (low.find(t) for t in terms if low.find(t) >= 0), default=0
        )
        start = max(0, at - width // 3)
        best = ("…" if start else "") + best[start : start + width].strip() + "…"
    return best


def trim_refs(t):
    """Drop the trailing reference/navbox block: footnote lists burn context and
    small models copy the `[1] [2]` markers instead of citing the article."""
    at = t.find("\n ↑")
    if at > len(t) * 0.5:
        return t[:at].rstrip() + "\n\n[…references and navigation boxes omitted]"
    return t


def clip(text, n):
    if len(text) <= n:
        return text
    cut = text[:n]
    for sep in ("\n", ". "):
        i = cut.rfind(sep, int(n * 0.75))
        if i > 0:
            return cut[: i + 1].rstrip() + "\n[…truncated; call wiki_read with a larger max_chars or a section for more]"
    return cut + "\n[…truncated]"


_HEADING = re.compile(r"(?m)^(#{1,6})\s+(.+)$")


def sections(md):
    """Split markdown into [(heading, body)] by ATX headings.

    The first chunk (before any heading) is returned with heading "" as the lead.
    """
    marks = list(_HEADING.finditer(md))
    out = []
    if not marks:
        return [("", md)]
    if marks[0].start() > 0:
        out.append(("", md[: marks[0].start()]))
    for n, m in enumerate(marks):
        end = marks[n + 1].start() if n + 1 < len(marks) else len(md)
        out.append((m.group(2).strip(), md[m.start() : end]))
    return out


def pick_sections(md, query=None, max_chars=8000):
    """Choose one section for a query, or list them when the article is too long.

    Returns (text, toc) where `toc` is None when the whole article fits.
    """
    if len(md) <= max_chars:
        return md, None
    parts = sections(md)
    if query:
        terms = {t.casefold() for t in WORD.findall(query) if len(t) > 2}
        best, score = None, 0
        for name, body in parts:
            if not name:
                continue
            sc = sum(body.casefold().count(t) for t in terms) + 5 * sum(
                name.casefold().count(t) for t in terms
            )
            if sc > score:
                best, score = (name, body), sc
        if best and score:
            return clip(best[1], max_chars), None
    toc = [(name, len(body)) for name, body in parts if name]
    return clip(parts[0][1] if parts else "", max_chars), toc


def norm_match(name, want):
    """A section name matches when either contains the other after folding."""
    a, b = fold(name), want
    return a == b or b in a or a in b


def _corpus_md(con, key, index):
    """Markdown for one title from the corpus, or None when only a slob index exists."""
    try:
        tbl = _text_table(con)
    except sqlite3.OperationalError:
        return None
    if tbl != "articles":
        return None
    row = con.execute(
        "SELECT a.seg, a.off, a.len, s.data FROM articles a "
        "LEFT JOIN md_seg s ON s.seg = a.seg WHERE a.key=? LIMIT 1", (key,)
    ).fetchone()
    if not row:
        return None
    seg, off, ln, data = row
    if data is not None:
        # solid segment: decompress the stream once, slice this article's range
        try:
            dctx = _seg_dctx(con, index)
            plain = dctx.decompress(data, max_output_size=64 << 20)
            return plain[off : off + ln].decode("utf-8", "replace")
        except Exception:
            return None
    # legacy layout: md was a per-article zstd blob
    blob = con.execute("SELECT md FROM articles WHERE key=? LIMIT 1", (key,)).fetchone()
    return _decompress(con, blob[0], index) if blob and blob[0] else None


def get(title, lang=None, max_chars=12000, index=None, query=None, section=None):
    qf = fold(title)
    for db, lg in dbs(lang, index):
        con = sqlite3.connect("file:%s?mode=ro" % db, uri=True)
        r = con.execute(
            "SELECT key, vol, bin, item FROM refs WHERE norm=? LIMIT 1", (qf,)
        ).fetchone()
        if not r:
            r = con.execute(
                "SELECT key, vol, bin, item FROM refs WHERE norm>=? AND norm<? "
                "ORDER BY length(norm) LIMIT 1",
                (qf, qf + "\U0010ffff"),
            ).fetchone()
        con.close()
        if r:
            url = wiki_url(r[0], lg)
            con = sqlite3.connect("file:%s?mode=ro" % db, uri=True)
            md = _corpus_md(con, r[0], index)
            con.close()
            if md:
                if section:
                    want = fold(section)
                    for name, body in sections(md):
                        if name and norm_match(name, want):
                            return {"title": r[0], "vol": r[1], "url": url,
                                    "text": clip(body, max_chars), "section": name}
                    return {"title": r[0], "vol": r[1], "url": url, "text": "",
                            "section": section, "error": "no such section",
                            "sections": [n for n, _b in sections(md) if n]}
                txt, toc = pick_sections(md, query or title, max_chars)
                out = {"title": r[0], "vol": r[1], "url": url, "text": txt}
                if toc:
                    out["sections"] = [{"heading": n, "chars": c} for n, c in toc]
                return out
            txt = trim_refs(article_text(r[1], r[2], r[3], max_chars * 2))
            return {"title": r[0], "vol": r[1], "url": url, "text": clip(txt, max_chars)}
    return None


_CACHE = os.path.join(INDEX_DIR, "cache")


def _cache_dir(index=None):
    index = index or _default
    d = os.path.join(index.index_dir, "cache")
    try:
        os.makedirs(d, exist_ok=True)
    except OSError:
        return None
    return d


def _links_db(lg, index=None):
    """Link graph for a language: ~/de/links.db today; ~/en/links.db once EN is built.

    Honours LINKS_DB for a single-language setup and otherwise looks for the per-language
    file, applying the same precedence but scoped to `index.links_db`.
    """
    index = index or _default
    if index.links_db and os.path.exists(index.links_db):
        return index.links_db
    cand = os.path.expanduser("~/%s/links.db" % (lg or "de"))
    return cand if os.path.exists(cand) else None
