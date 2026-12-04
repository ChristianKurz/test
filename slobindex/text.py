"""Shared text utilities: folding, size formatting, HTML stripping.

These were copied into up to six modules; each copy was a place where a title could
normalise differently from the others and change which articles the search and the
link graph thought were the same. One definition here, everyone imports it.
"""

from __future__ import annotations

import html as _html
import re
import unicodedata

_WS = re.compile(r"[ \t\r\f\v]+")
_NL3 = re.compile(r"\n{3,}")
_REFMARK = re.compile(r"\[\s*\d+\s*\]")

# The block that precedes every aard2 article (table of contents + stylesheet links).
# Thrown away by text extraction; identical across build_index/build_links/build_markdown.
_HDR = re.compile(r'<details[^>]*id="a2-article-header".*?</details>', re.S | re.I)
_SCRIPT_STYLE = re.compile(r"<(script|style)\b[^>]*>.*?</\1>", re.S | re.I)
_BR = re.compile(r"<br\s*/?>", re.I)
_BLOCK = re.compile(r"</(p|div|li|h[1-6]|tr|table|dd|dt|figure|caption)>", re.I)
_TAG = re.compile(r"<[^>]*>")


def fold(s: str) -> str:
    """Casefold + diacritics-strip a title, for comparing and looking it up.

    This is the key-equality used by the search index and the link graph: `Bauhaus`,
    `Bauhaus (Begriffsklärung)` and `Tübingen` all funnel through here, so a change to
    this function changes which articles merge.
    """
    s = unicodedata.normalize("NFKD", s)
    s = "".join(c for c in s if not unicodedata.combining(c))
    return " ".join(s.casefold().split())


def human(n: float) -> str:
    """Bytes with a unit, compact: 512, 1.5 KB, 3.2 GB."""
    for unit in ("B", "KB", "MB", "GB"):
        if n < 1024:
            return "%.1f %s" % (n, unit)
        n /= 1024.0
    return "%.1f TB" % n


def human_duration(sec: float) -> str:
    """Seconds as a readable time: 45s, 12.3 min, 1.4 h."""
    if sec < 90:
        return "%.0fs" % sec
    if sec < 5400:
        return "%.1f min" % (sec / 60)
    return "%.1f h" % (sec / 3600)


def html_to_text(markup: str, limit: int | None = None) -> str:
    """Plain text from an aard2 article body, for snippets and search.

    block tags become newlines (so tables and lists keep their shape), everything
    else is stripped, footnote markers go away.
    """
    t = _HDR.sub(" ", markup, count=1)
    t = _SCRIPT_STYLE.sub(" ", t)
    t = _BR.sub("\n", t)
    t = _BLOCK.sub("\n", t)
    t = _TAG.sub(" ", t)
    t = _html.unescape(t).replace("\xa0", " ")
    t = _WS.sub(" ", t)
    t = _NL3.sub("\n\n", t).strip()
    t = _REFMARK.sub("", t)
    return t[:limit] if limit else t
