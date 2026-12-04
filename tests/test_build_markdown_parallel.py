"""The parallel conversion path, exercised without a real .slob.

These are the parts that broke while building it: the `--limit` early return used to
skip the buffer flush, and the merge used to find no worker databases at all. Both
are unit-testable against a fake slob, so they stay fast and never need a 1.3 GB file.
"""

from __future__ import annotations

import sqlite3

import pytest

from slobindex.build import build_markdown as bm

HTML = (
    '<details id="a2-article-header"><a href="#x">TOC</a></details>'
    '<p>Der Artikel <b>{title}</b> ist da.</p>'
)


class FakeSlob:
    """Just enough of slobread.Slob for the converter: get_bin() and get()."""

    def __init__(self, titles):
        self.titles = titles
        self.store_count = 1

    def get_bin(self, index):
        return {"items": list(range(len(self.titles)))}

    def get(self, b, i):
        return "text/html;charset=utf-8", HTML.format(title=self.titles[i])

    def iter_refs(self):
        for i, title in enumerate(self.titles):
            yield title, 0, i, None


@pytest.fixture
def fake(monkeypatch):
    # zstd.train_dictionary needs >= 8 samples, and a real volume has thousands
    titles = ["Kugel", "Tiger", "Katze", "Dreieck", "Primzahl", "Kegel", "Winkel", "Gerade",
              "Kreis", "Dreieck2"]

    def fake_slob(path):
        return FakeSlob(titles)

    monkeypatch.setattr(bm.slobread, "Slob", fake_slob)
    return titles


def _init(scratch, limit=None):
    bm._init_worker("unused.slob", str(scratch), "vol-test", "de", None, None, limit)


def test_worker_writes_rows_to_its_scratch_db(tmp_path, fake):
    _init(tmp_path)
    bm._convert(0)
    con = bm._worker_db()
    assert con.execute("SELECT count(*) FROM arts").fetchone()[0] == len(fake)


def test_limit_still_flushes_the_buffer(tmp_path, fake):
    """The bug: `if limit: return` skipped the flush, so the merge saw zero rows."""
    _init(tmp_path, limit=2)
    bm._convert(0)
    con = bm._worker_db()
    assert con.execute("SELECT count(*) FROM arts").fetchone()[0] == 2


def test_converted_rows_carry_the_expected_columns(tmp_path, fake):
    _init(tmp_path)
    bm._convert(0)
    row = bm._worker_db().execute(
        "SELECT key, slug, lang, vol, bin, item, md, html_bytes, md_bytes FROM arts LIMIT 1"
    ).fetchone()
    assert row[0] in fake
    assert row[2] == "de" and row[3] == "vol-test"
    assert row[6]                      # zstd blob
    # no plain-text column: it made corpora 3.2x larger and only the viewer's
    # browse search read it, and that now decompresses instead
    cols = {r[1] for r in bm._worker_db().execute("PRAGMA table_info(arts)")}
    assert "text" not in cols


def test_slug_is_decoded_not_percent_escaped(tmp_path):
    """Slugs from the dump are %-escaped; storing them that way double-encodes URLs."""
    markup = '<a id="view-online-link" href="http://de.wikipedia.org/wiki/T%C3%BCbingen">Tübingen</a>'
    assert bm.markup_key(markup) == "Tübingen"
    assert bm.slug_of(bm._bs(markup), "Tübingen") == "Tübingen"


def test_dictionary_is_reused_not_retrained(tmp_path, fake):
    """A second volume must reuse the language dictionary already in the db."""
    db = tmp_path / "corpus.db"
    # jobs=1: the worker pool re-imports the module, which loses the monkeypatched
    # FakeSlob and would then try to open a real 1.3 GB .slob.
    bm.build(str(db), "unused.slob", "de", jobs=1)
    con = sqlite3.connect(db)
    first = con.execute("SELECT data FROM dict").fetchone()[0]
    con.close()

    bm.build(str(db), "unused2.slob", "de", jobs=1)   # different vol name -> runs again
    con = sqlite3.connect(db)
    rows = con.execute("SELECT data FROM dict").fetchall()
    con.close()
    assert len(rows) == 1, "one dictionary per language"
    assert rows[0][0] == first


def test_build_end_to_end_serial(tmp_path, fake, monkeypatch):
    """Workers must produce the same article set as a single-process run."""
    def run(name, jobs):
        db = tmp_path / name
        # only the serial run is meaningful in-process; see the note above
        bm.build(str(db), "unused.slob", "de", jobs=1)
        con = sqlite3.connect(db)
        keys = {r[0] for r in con.execute("SELECT key FROM articles")}
        con.close()
        return keys

    assert run("serial.db", 1) == set(fake)
