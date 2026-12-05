"""Tiny synthetic corpus + index, built at import time and reused by every test.

The point of this module is speed: the real index is 5 GB and a slob volume is
1.3 GB. Everything here is a few kilobytes and built in milliseconds, so the test
suite stays under a couple of seconds and iteration does not cost minutes.
"""

from __future__ import annotations

import sqlite3

import zstandard as zstd

from slobindex.schema import SCHEMA as CORPUS_SCHEMA
from slobindex.schema import SCHEMA as INDEX_SCHEMA


def make_index(path, lang="de", rows=None):
    """A minimal unified corpus: articles (md) + refs + contentless fts + docs/edges."""
    rows = rows or [
        # key, vol, bin, item, markdown text
        ("Bauhaus", "dewiki-vol-01", 1, 1, "# Bauhaus\nDas Staatliche Bauhaus war eine Kunstschule."),
        ("Bauhaus Galan", "dewiki-vol-01", 1, 2, "Die Bauhaus-Galan ist ein Leichtathletik-Meeting."),
        ("Tiger", "dewiki-vol-01", 2, 1, "Der Tiger ( Panthera tigris ) ist eine Großkatze."),
        ("TIGER", "dewiki-vol-01", 2, 2, "TIGER ist ein Datenformat des US Census Bureau."),
        ("Katze", "dewiki-vol-01", 3, 1, "Die Hauskatze ist die Haustierform der Falbkatze."),
        ("Kalibrierung", "dewiki-vol-01", 4, 1, "Kalibrierung ist ein Messprozess der Messtechnik."),
    ]
    con = sqlite3.connect(path)
    con.executescript(INDEX_SCHEMA)
    con.execute("INSERT OR REPLACE INTO meta VALUES('lang:dewiki-vol-01',?)", (lang,))
    # one real dictionary so the zstd blobs decompress
    dic = zstd.train_dictionary(16 * 1024, [r[4].encode() for r in rows] * 16)
    con.execute("INSERT OR REPLACE INTO dict VALUES(?,?,?)", ("wiki:de", lang, dic.as_bytes()))
    # one solid segment holding every fixture article (the production layout)
    from slobindex.segments import SegmentWriter

    w = SegmentWriter(level=3, dict_data=dic.as_bytes(), per_segment=10_000)
    for key, _vol, _b, _i, text in rows:
        w.add(key, text)
    segs, offs = w.close()
    con.executemany("INSERT OR REPLACE INTO md_seg VALUES(?,?)", segs)
    seg_of = {k: (s0, off, ln) for k, s0, off, ln in offs}
    for key, vol, b, i, text in rows:
        seg, off, ln = seg_of[key]
        con.execute("INSERT OR REPLACE INTO refs VALUES(?,?,?,?,?)", (key.casefold(), key, vol, b, i))
        con.execute("INSERT OR REPLACE INTO articles VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
                    (key, key.replace(" ", "_"), lang, vol, b, i, seg, off, ln,
                     len(text)*4, len(text), 0))
        con.execute("INSERT OR REPLACE INTO docs VALUES(?,?,?,?,?,?,?,?,?)",
                    (b, key, key.casefold(), vol, b, i, None, None, key.replace(" ", "_")))
        con.execute("INSERT INTO fts(key,vol,bin,item,text,rowid) VALUES(?,?,?,?,?,(SELECT rowid FROM articles WHERE key=?))",
                    (key, vol, b, i, text, key))
    con.commit()
    con.close()
    return path


def make_corpus(path, lang="de", articles=None):
    """A minimal markdown corpus: articles + one dictionary."""
    articles = articles or {
        "Bauhaus": "# Bauhaus\n\nDas **Bauhaus** war eine Kunstschule.\n\n$$a^2 + b^2 = c^2$$\n",
        "Kugel": "## Kugel\n\nDie Kugel ist rund, $r$ ist der Radius.\n",
    }
    con = sqlite3.connect(path)
    con.executescript(CORPUS_SCHEMA)
    samples = [md.encode() for md in articles.values()]
    dic = zstd.train_dictionary(16 * 1024, samples * 16)
    con.execute("INSERT OR REPLACE INTO dict VALUES(?,?,?)", ("wiki:%s" % lang, lang, dic.as_bytes()))
    cctx = zstd.ZstdCompressor(level=3, dict_data=dic)
    for key, md in articles.items():
        con.execute(
            "INSERT OR REPLACE INTO articles VALUES(?,?,?,?,?,?,?,?,?)",
            (key, key.replace(" ", "_"), lang, "dewiki-vol-01", 0, 0,
             cctx.compress(md.encode()), len(md) * 4, len(md)),
        )
    con.execute("INSERT OR REPLACE INTO meta VALUES('complete:dewiki-vol-01',?)", (str(len(articles)),))
    con.commit()
    con.close()
    return path
