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

Tables: articles(key, slug, lang, vol, bin, item, md BLOB, bytes_*)
  md   zstd(markdown, dict), the full article
dict(name, lang, data)   -- the zstd dictionary, ~256 KB per language
"""
import html as _html
import re
import sys
import urllib.parse

import zstandard as zstd

SCHEMA = """
CREATE TABLE IF NOT EXISTS articles(
  key   TEXT PRIMARY KEY,
  slug  TEXT,
  lang  TEXT,
  vol   TEXT NOT NULL,
  bin   INTEGER NOT NULL,
  item  INTEGER NOT NULL,
  md    BLOB NOT NULL,          -- zstd(markdown)
  html_bytes INTEGER,           -- source markup size, for the ratio report
  md_bytes   INTEGER            -- uncompressed markdown size
);
-- Measured: storing the full plain text next to the compressed markdown made the
-- corpus 3.2x larger (43.6 MB of text vs 19.8 MB of zstd'd markdown per 3000
-- articles) and only the viewer's browse search read it, which now decompresses.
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



DICT_SIZE = 110 * 1024
# Measured over 300 real articles: 19 -> 12 costs 3.7 % size and saves 64 % time.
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


def markup_key(markup):
    """The article's own title, from the header link the slob puts in every page."""
    m = _KEY_RE.search(markup[:4000])
    return _html.unescape(m.group(1)).strip() if m else None
