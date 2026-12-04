"""Link-graph leaf helpers for the unified corpus builder.

This is the LIVE part of what used to be build_links.py: the builder machinery
(docs/edges/lead) was superseded by slobindex.build.build_corpus, which writes the whole
graph in one pass. These two functions plus their regexes are what it still needs.
"""
import html as html
import re
import urllib.parse

from ..text import fold

_TITLE = re.compile(r'<a[^>]*id="view-online-link"[^>]*href="([^"]*)"[^>]*>(.*?)</a>', re.S)
_GEO = re.compile(r'href="geo:(-?\d+(?:\.\d+)?),(-?\d+(?:\.\d+)?)"', re.I)
_HREF = re.compile(r'href="([^"]*)"', re.I)
_SKIP_PREFIX = ("#", "http:", "https:", "~/", "geo:", "mailto:", "ftp:", "javascript:", "data:", "tel:")
LIST_ARTICLE = re.compile(r"^(Liste|Liste der|Liste von|Lists? of)\b", re.I)


def markup_title(markup):
    """Article title from the page header, or None."""
    m = _TITLE.search(markup)
    if not m:
        return None
    t = re.sub(r"<[^>]*>", "", m.group(2))
    return html.unescape(t).replace("\xa0", " ").strip()


# group(1) = href (avoided: not a reliable slug, see article_slug), group(2) = label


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


