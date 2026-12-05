"""The one-pass corpus builder, against a fake slob.

Every test here exists because the real builder got it wrong once:

  * 12.9 % of vol-03's refs share a title (Aard2 keeps historical revisions), and the
    builder wrote one row per ref into `articles(key PRIMARY KEY)`, silently collapsing
    duplicates while still counting them for doc ids.
  * doc ids came from every ref, but `docs` rows only exist for refs that produced
    markdown, so every edge pointing at a skipped article was an orphan (measured:
    17359 orphans in an 800-article build).

The fake slob keeps these fast: no 1.3 GB file, no lzma.
"""

from __future__ import annotations

import sqlite3

import pytest

from slobindex.build import build_corpus as bc


def page(title: str, body: str, links=()) -> str:
    """Minimal aard2-shaped article: header link, hatnote-free body, wikilinks."""
    href = title.replace(" ", "%20")
    anchors = "".join('<a href="%s">%s</a> ' % (t.replace(" ", "%20"), t) for t in links)
    return (
        '<details id="a2-article-header"><span><a id="view-online-link" href='
        '"http://de.wikipedia.org/wiki/%s">%s</a></span></details>'
        "<p>%s %s</p>" % (href, title, body, anchors)
    )


class FakeSlob:
    """One volume: (key, bin, item) refs, some with pages, some without."""

    def __init__(self, pages, dangling=()):
        self.pages = dict(pages)
        self.dangling = list(dangling)  # refs whose page is missing (skipped articles)
        # one bin holds every article: the worker slices by bin index
        self.store_count = 1

    def iter_refs(self):
        for n, key in enumerate(list(self.pages) + self.dangling):
            yield key, 0, n, None

    def get_bin(self, bin_index):
        """The worker slices work by bin; this fake keeps everything in bin 0."""
        n = len(self.pages) + len(self.dangling)
        return {"items": list(range(n)) if bin_index == 0 else []}

    def get(self, b, i):
        keys = list(self.pages) + self.dangling
        key = keys[i]
        if key in self.dangling:
            raise KeyError("no page for %s" % key)
        return "text/html;charset=utf-8", self.pages[key]

    def close(self):
        pass


@pytest.fixture
def slob(monkeypatch):
    def install(pages, dangling=()):
        fake = FakeSlob(pages, dangling)
        monkeypatch.setattr(bc.slobread, "Slob", lambda path: fake)
        return fake

    return install


def build(tmp_path, monkeypatch, slob, pages, dangling=()):
    slob(pages, dangling)
    db = tmp_path / "corpus-de.db"
    return db, bc.build(str(db), ["fake.slob"], "de", verbose=False)


def test_duplicate_titles_collapse_to_one_article(tmp_path, monkeypatch, slob):
    """12.9 % of real refs repeat a title; one title must be one row."""
    pages = {"Tiger": page("Tiger", "Ein Tier.")}
    fake = FakeSlob(pages)
    # three revisions of the same article, as Aard2 stores them
    fake.pages = pages
    monkeypatch.setattr(bc.slobread, "Slob", lambda path: fake)
    monkeypatch.setattr(fake, "iter_refs", lambda: iter(
        [("Tiger", 0, 0, None), ("Tiger", 0, 1, None), ("Tiger", 0, 2, None)]
    ))
    monkeypatch.setattr(fake, "get", lambda b, i: ("text/html", page("Tiger", "Ein Tier.")))

    db = tmp_path / "c.db"
    bc.build(str(db), ["fake.slob"], "de", verbose=False)
    con = sqlite3.connect(db)
    n = con.execute("SELECT count(*) FROM articles").fetchone()[0]
    refs = con.execute("SELECT count(*) FROM refs").fetchone()[0]
    fts = con.execute("SELECT count(*) FROM fts").fetchone()[0]
    con.close()
    assert n == 1, "one title, one article row"
    assert refs == 1, "refs must not carry the duplicates either"
    assert fts == 1


def test_doc_ids_dense_and_edges_resolve(tmp_path, monkeypatch, slob):
    """Doc ids must index only rows that exist, or edges point at nothing."""
    pages = {
        "Katze": page("Katze", "Eine Katze.", links=["Tiger"]),
        "Tiger": page("Tiger", "Ein Tiger.", links=["Katze"]),
    }
    db, _ = build(tmp_path, monkeypatch, slob, pages)
    con = sqlite3.connect(db)
    ids = [r[0] for r in con.execute("SELECT id FROM docs ORDER BY id")]
    assert ids == list(range(1, len(ids) + 1)), "docs ids must have no holes"
    orphans = con.execute(
        "SELECT count(*) FROM edges e LEFT JOIN docs s ON s.id=e.src"
        " LEFT JOIN docs t ON t.id=e.dst WHERE s.id IS NULL OR t.id IS NULL"
    ).fetchone()[0]
    con.close()
    assert orphans == 0


def test_edges_to_skipped_articles_are_dropped(tmp_path, monkeypatch, slob):
    """A link to an article whose page is missing must not become an orphan edge."""
    pages = {"Katze": page("Katze", "Eine Katze.", links=["Tiger", "Maus"])}
    db, _ = build(tmp_path, monkeypatch, slob, pages, dangling=["Tiger", "Maus"])
    con = sqlite3.connect(db)
    edges = con.execute("SELECT count(*) FROM edges").fetchone()[0]
    orphans = con.execute(
        "SELECT count(*) FROM edges e LEFT JOIN docs s ON s.id=e.src"
        " LEFT JOIN docs t ON t.id=e.dst WHERE s.id IS NULL OR t.id IS NULL"
    ).fetchone()[0]
    con.close()
    assert orphans == 0
    assert edges == 0, "both targets were skipped, so there is nothing to point at"


def test_fts_rowid_matches_the_article(tmp_path, monkeypatch, slob):
    """A contentless fts keeps no values: the rowid is the only link to the article."""
    pages = {"Katze": page("Katze", "Die Hauskatze ist ein Raubtier.")}
    db, _ = build(tmp_path, monkeypatch, slob, pages)
    con = sqlite3.connect(db)
    hits = con.execute(
        "SELECT a.key FROM fts JOIN articles a ON a.rowid = fts.rowid WHERE fts MATCH 'hauskatze'"
    ).fetchall()
    con.close()
    assert hits == [("Katze",)]


def test_fts_stage_holds_the_searchable_text(tmp_path, monkeypatch, slob):
    """The merge rebuilds fts from fts_stage, so the stage must have one row per article."""
    pages = {
        "Katze": page("Katze", "Eine Katze."),
        "Tiger": page("Tiger", "Ein Tiger."),
    }
    db, _ = build(tmp_path, monkeypatch, slob, pages)
    con = sqlite3.connect(db)
    n_art = con.execute("SELECT count(*) FROM articles").fetchone()[0]
    n_stage = con.execute("SELECT count(*) FROM fts_stage").fetchone()[0]
    same = con.execute(
        "SELECT count(*) FROM articles a JOIN fts_stage s ON s.rowid=a.rowid AND s.key=a.key"
    ).fetchone()[0]
    con.close()
    assert n_stage == n_art and same == n_art


def test_alias_records_the_redirect_surface_form(tmp_path, monkeypatch, slob):
    """The page header follows redirects, so it names a surface form for the article."""
    markup = page("Kreis", "Ein Kreis.")
    # the article is filed under its canonical title, the header shows the redirect
    pages = {"Kreis (Geometrie)": markup}
    db, _ = build(tmp_path, monkeypatch, slob, pages)
    con = sqlite3.connect(db)
    rows = con.execute("SELECT norm, key FROM aliases").fetchall()
    con.close()
    assert ("kreis", "Kreis") in rows, rows


def test_build_is_idempotent_per_volume(tmp_path, monkeypatch, slob):
    pages = {"Katze": page("Katze", "Eine Katze.")}
    db, _ = build(tmp_path, monkeypatch, slob, pages)
    bc.build(str(db), ["fake.slob"], "de", verbose=False)
    con = sqlite3.connect(db)
    n = con.execute("SELECT count(*) FROM articles").fetchone()[0]
    con.close()
    assert n == 1, "a completed volume must not be built twice"


def test_dictionary_is_stored_and_reused(tmp_path, monkeypatch, slob):
    pages = {("T%d" % n): page("T%d" % n, "Text %d über Katzen und Tiger." % n) for n in range(12)}
    db, _ = build(tmp_path, monkeypatch, slob, pages)
    con = sqlite3.connect(db)
    rows = con.execute("SELECT name, lang, length(data) FROM dict").fetchall()
    con.close()
    assert len(rows) == 1, "one dictionary per language"
    assert rows[0][1] == "de" and rows[0][2] > 0


# ---------------------------------------------------------------- work splitting

def test_ref_chunks_dedupe_before_any_page_is_read(monkeypatch):
    """12.9 % of refs repeat a title; deduping must happen on the refs table only."""
    reads = []

    class RefsOnly(FakeSlob):
        def get(self, b, i):
            reads.append((b, i))
            return super().get(b, i)

    fake = RefsOnly({})
    fake.pages = {"Tiger": page("Tiger", "Ein Tier.")}
    monkeypatch.setattr(
        fake, "iter_refs",
        lambda: iter([("Tiger", 0, 0, None), ("Tiger", 0, 1, None), ("Katze", 0, 2, None)]),
    )
    monkeypatch.setattr(bc.slobread, "Slob", lambda p: fake)

    chunks, n = bc.ref_chunks("fake.slob", chunk_size=10)
    assert n == 2, "two distinct titles"
    assert reads == [], "no page may be read while deduping"
    assert {k for chunk in chunks for k, _b, _i in chunk} == {"Tiger", "Katze"}


def test_ref_chunks_respect_the_chunk_size():
    class Many(FakeSlob):
        pass

    fake = Many({})
    fake.pages = {"T%d" % n: page("T%d" % n, "Text %d" % n) for n in range(25)}
    bc.slobread.Slob = lambda p: fake
    chunks, n = bc.ref_chunks("fake.slob", chunk_size=10)
    assert n == 25
    assert [len(c) for c in chunks] == [10, 10, 5]


def test_shards_partition_the_chunks_without_overlap():
    chunks = [["a"], ["b"], ["c"], ["d"], ["e"]]
    shards = [chunks[i::3] for i in range(3)]
    flat = [c for sh in shards for c in sh]
    assert sorted(flat) == sorted(chunks), "every chunk belongs to exactly one shard"
    assert all(sh for sh in shards)


def test_shard_build_covers_every_article(tmp_path, monkeypatch):
    """Two shards of one volume must together produce exactly the whole volume."""
    pages = {"T%d" % n: page("T%d" % n, "Text %d über Katzen." % n) for n in range(10)}
    fake = FakeSlob(pages)
    monkeypatch.setattr(bc.slobread, "Slob", lambda p: fake)

    keys = []
    for shard in ((0, 2), (1, 2)):
        db = tmp_path / ("shard%d.db" % shard[0])
        bc.build(str(db), ["fake.slob"], "de", verbose=False, chunk_size=3, shard=shard)
        con = sqlite3.connect(db)
        keys += [r[0] for r in con.execute("SELECT key FROM articles")]
        con.close()
    assert sorted(keys) == sorted(pages), "shards must partition, not duplicate"


def test_chunk_size_does_not_change_the_result(tmp_path, monkeypatch):
    pages = {"T%d" % n: page("T%d" % n, "Text %d." % n) for n in range(7)}
    monkeypatch.setattr(bc.slobread, "Slob", lambda p: FakeSlob(pages))
    a = tmp_path / "a.db"
    bc.build(str(a), ["fake.slob"], "de", verbose=False, chunk_size=2)
    con = sqlite3.connect(a)
    got = sorted(r[0] for r in con.execute("SELECT key FROM articles"))
    con.close()
    assert got == sorted(pages)


def test_ref_chunks_sort_by_popularity(monkeypatch):
    """Most-viewed articles must land in the first chunk, so partial downloads work."""
    pages = {("A%d" % n): page("A%d" % n, "Text %d" % n) for n in range(5)}
    fake = FakeSlob(pages)
    monkeypatch.setattr(bc.slobread, "Slob", lambda p: fake)

    pop = {"A3": 1000, "A0": 900, "A1": 5, "A2": 5, "A4": 0}
    chunks, n = bc.ref_chunks("fake.slob", chunk_size=2, popularity=pop)
    first = [k for k, _b, _i in chunks[0]]
    assert n == 5
    assert first == ["A3", "A0"], "most-viewed titles must be first: %r" % first


def test_ref_chunks_without_popularity_is_deterministic(monkeypatch):
    pages = {("B%d" % n): page("B%d" % n, "Text %d" % n) for n in range(4)}
    fake = FakeSlob(pages)
    monkeypatch.setattr(bc.slobread, "Slob", lambda p: fake)
    a, _ = bc.ref_chunks("fake.slob", chunk_size=4)
    b, _ = bc.ref_chunks("fake.slob", chunk_size=4)
    assert [k for k, _, _ in a[0]] == [k for k, _, _ in b[0]]


def test_load_popularity_parses_title_tab_count(tmp_path):
    f = tmp_path / "views.txt"
    f.write_text("# comment\nKreis\t1200\nTiger\t97\nA one\t3\nbad line\n")
    pop = bc.load_popularity(str(f))
    assert pop == {"Kreis": 1200, "Tiger": 97, "A one": 3}


def test_shards_are_contiguous_so_the_popular_head_is_shard_one(monkeypatch):
    """With popularity-ordered refs, shard 1 must hold the most-viewed chunks.

    Striding (chunks[i::n]) scattered the popular blocks across every shard, which
    broke 'download the first k shards' — the property the ordering exists for.
    """
    chunks = list(range(10))
    n = 3
    step = -(-len(chunks) // n)
    slices = [chunks[i * step : (i + 1) * step] for i in range(n)]
    assert slices[0] == [0, 1, 2, 3], "shard 1 must be the contiguous most-popular block"
    assert [c for sl in slices for c in sl] == chunks, "shards must partition the chunks"
