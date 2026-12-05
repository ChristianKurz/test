"""Merging per-volume corpora, with the failure that actually happened.

Fast: two tiny parts built with the real builder against a fake slob, then merged.
"""

from __future__ import annotations

import sqlite3

import pytest

from slobindex.build import build_corpus as bc
from slobindex.build import merge_corpus as mc


class FakeSlob:
    def __init__(self, pages):
        self.pages = list(pages.items())
        self.store_count = 1

    def iter_refs(self):
        for i, (key, _markup) in enumerate(self.pages):
            yield key, 0, i, None

    def get_bin(self, bin_index):
        return {"items": list(range(len(self.pages))) if bin_index == 0 else []}

    def get(self, b, i):
        return "text/html;charset=utf-8", self.pages[i][1]

    def close(self):
        pass


def page(title, body):
    return (
        '<a id="view-online-link" href="http://de.wikipedia.org/wiki/%s">%s</a>'
        "<p>%s</p>" % (title.replace(" ", "%20"), title, body)
    )


@pytest.fixture
def two_parts(tmp_path, monkeypatch):
    """Two corpora that look like two volumes of the same language."""
    made = []
    for part, titles in (("01", {"Katze": "Die Hauskatze jagt."}),
                         ("02", {"Tiger": "Der Tiger brüllt."})):
        monkeypatch.setattr(bc.slobread, "Slob", lambda p, t=titles: FakeSlob(
            {k: page(k, v) for k, v in t.items()}))
        db = tmp_path / ("corpus-part-de-vol%s.db" % part)
        bc.build(str(db), ["fake.slob"], "de", verbose=False)
        made.append(str(db))
    return made


def test_merge_keeps_every_article(two_parts, tmp_path):
    out = tmp_path / "out"
    stats = mc.merge(str(tmp_path), str(out), verbose=False)
    assert stats["de"]["articles"] == 2
    con = sqlite3.connect(str(out / "corpus-de.db"))
    keys = {r[0] for r in con.execute("SELECT key FROM articles")}
    con.close()
    assert keys == {"Katze", "Tiger"}


def test_search_works_after_merge(two_parts, tmp_path):
    """The bug: a contentless fts stores no values, so a naive copy made it unsearchable."""
    out = tmp_path / "out"
    mc.merge(str(tmp_path), str(out), verbose=False)
    con = sqlite3.connect(str(out / "corpus-de.db"))
    hits = con.execute(
        "SELECT a.key FROM fts JOIN articles a ON a.rowid=fts.rowid WHERE fts MATCH 'hauskatze'"
    ).fetchall()
    con.close()
    assert hits == [("Katze",)]


def test_verbose_merge_does_not_crash(two_parts, tmp_path, capsys):
    """The summary line once mixed %-style named and positional placeholders."""
    mc.merge(str(tmp_path), str(tmp_path / "out"), verbose=True)
    out = capsys.readouterr().out
    assert "articles" in out and "edges" in out


def test_merge_drops_the_stage_table(two_parts, tmp_path):
    out = tmp_path / "out"
    mc.merge(str(tmp_path), str(out), verbose=False)
    con = sqlite3.connect(str(out / "corpus-de.db"))
    names = {r[0] for r in con.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    con.close()
    assert "fts_stage" not in names, "the stage is a build aid, not part of the corpus"
    assert "articles" in names and "fts" in names


def test_no_parts_is_an_error(tmp_path):
    with pytest.raises(SystemExit):
        mc.merge(str(tmp_path), str(tmp_path / "out"), verbose=False)


def test_language_is_parsed_from_the_part_name():
    assert mc.language_of("/x/corpus-part-de-vol03.db") == "de"
    assert mc.language_of("corpus-part-en-vol07.db") == "en"
    # sharded volumes carry the shard index; the language is still readable
    assert mc.language_of("corpus-part-de-vol01-s2.db") == "de"


def test_a_misnamed_part_fails_loudly():
    """The merge must not guess: a wrong name would file the volume under the wrong language."""
    with pytest.raises(SystemExit, match="bad part name"):
        mc.language_of("corpus-part-01.db")


def test_schema_filter_keeps_the_stage_but_skips_fts_shadows():
    assert mc._keep_schema("CREATE TABLE fts_stage(rowid INTEGER PRIMARY KEY, key TEXT)")
    assert not mc._keep_schema("CREATE TABLE 'fts_data'(id INTEGER PRIMARY KEY, block BLOB)")
    assert not mc._keep_schema("CREATE TABLE sqlite_sequence(name,seq)")
    assert mc._keep_schema("CREATE TABLE articles(key TEXT PRIMARY KEY)")


def test_a_corpus_with_orphan_edges_fails_verification(two_parts, tmp_path):
    out = tmp_path / "out"
    mc.merge(str(tmp_path), str(out), verbose=False)
    con = sqlite3.connect(str(out / "corpus-de.db"))
    con.execute("INSERT INTO edges VALUES(999, 1000)")
    con.commit()
    with pytest.raises(SystemExit, match="orphan edges"):
        mc.verify_one(con, "corpus-de.db")
    con.close()


def test_docs_and_articles_counts_stay_equal_across_shards(tmp_path, monkeypatch):
    """The de CI failure: after merging volume parts, docs(5,185,297) > articles(5,147,202).

    Two parts can each carry the same canonical title; the merge must collapse both
    tables identically or the runtime's docs!=articles invariant breaks.
    """
    from slobindex.build import build_corpus as bc

    # The real failure: the page HEADER says "Kreis" (follows the redirect) while the
    # refs title is "Kreis (Geometrie)". markup_key() returns "Kreis", but the worker
    # files the article under the refs key. When two shards both carry this redirect,
    # the merge must still collapse articles and docs identically.
    pages = {
        "Kreis (Geometrie)": page("Kreis", "Ein Kreis."),   # header != refs title
        "Tiger": page("Tiger", "Ein Tiger."),
        "Katze": page("Katze", "Eine Katze."),
    }
    monkeypatch.setattr(bc.slobread, "Slob", lambda p: FakeSlob(pages))

    part1 = tmp_path / "corpus-part-de-vol01-s1.db"
    part2 = tmp_path / "corpus-part-de-vol02-s1.db"
    # Two DIFFERENT volumes that both carry the same canonical title. This is the real
    # de case: a title duplicated across parts makes articles (PRIMARY KEY) collapse it
    # while docs keeps both if the merge forgets the unique index on docs.key.
    bc.build(str(part1), ["fake.slob"], "de", verbose=False, chunk_size=10)
    bc.build(str(part2), ["fake.slob"], "de", verbose=False, chunk_size=10)

    out = tmp_path / "out"
    stats = mc.merge(str(tmp_path), str(out), verbose=False)
    assert stats["de"]["articles"] == stats["de"]["docs"], stats["de"]


def test_merge_keeps_one_coherent_doc_per_title(tmp_path, monkeypatch):
    """The unique index must make docs collapse to one row per title, not just equal counts."""
    from slobindex.build import build_corpus as bc

    pages = {"Katze": page("Katze", "Eine Katze."), "Tiger": page("Tiger", "Ein Tiger.")}
    monkeypatch.setattr(bc.slobread, "Slob", lambda p: FakeSlob(pages))
    for vol in ("01", "02"):
        bc.build(str(tmp_path / ("corpus-part-de-vol%s-s1.db" % vol)), ["fake.slob"], "de", verbose=False)

    mc.merge(str(tmp_path), str(tmp_path / "out"), verbose=False)
    con = sqlite3.connect(str(tmp_path / "out" / "corpus-de.db"))
    rows = con.execute("SELECT key, count(*) FROM docs GROUP BY key HAVING count(*) > 1").fetchall()
    total = con.execute("SELECT count(*) FROM docs").fetchone()[0]
    keys = con.execute("SELECT count(DISTINCT key) FROM docs").fetchone()[0]
    con.close()
    assert rows == [], "no title may have more than one docs row: %r" % rows
    assert total == keys == 2


def test_solid_segments_survive_the_merge(two_parts, tmp_path):
    """md_seg must be merged with shifted ids, and every article must still read."""
    out = tmp_path / "out"
    mc.merge(str(tmp_path), str(out), verbose=False)
    con = sqlite3.connect(str(out / "corpus-de.db"))
    n_seg = con.execute("SELECT count(*) FROM md_seg").fetchone()[0]
    dangling = con.execute(
        "SELECT count(*) FROM articles a LEFT JOIN md_seg s ON s.seg=a.seg WHERE s.seg IS NULL"
    ).fetchone()[0]
    con.close()
    assert n_seg >= 1
    assert dangling == 0, "an article points at a segment that was not merged"


def test_article_text_reads_from_a_solid_segment(two_parts, tmp_path):
    """The reader must reconstruct an article from its segment byte range."""
    from slobindex import core

    out = tmp_path / "out"
    mc.merge(str(tmp_path), str(out), verbose=False)
    # dbs() looks for <data_dir>/index/<lang>.db
    (out / "index").mkdir(exist_ok=True)
    (out / "index" / "de.db").write_bytes((out / "corpus-de.db").read_bytes())
    idx = core.Index(data_dir=str(out), links_db=str(out / "links.db"))
    idx.vi = False
    r = core.get("Katze", "de", 2000, index=idx)
    assert r and "Hauskatze" in r["text"]


def test_merged_articles_are_ordered_by_popularity(tmp_path, monkeypatch):
    """The shipped file must be pop-ordered; parts merge per volume, which is not."""
    from slobindex.build import build_corpus as bc

    pages = {"Katze": page("Katze", "Eine Katze."), "Tiger": page("Tiger", "Ein Tiger.")}
    monkeypatch.setattr(bc.slobread, "Slob", lambda p: FakeSlob(pages))
    pop = {"Tiger": 5000, "Katze": 10}
    for vol in ("01", "02"):
        bc.build(str(tmp_path / ("corpus-part-de-vol%s-s1.db" % vol)), ["fake.slob"],
                 "de", verbose=False, popularity=pop)
    mc.merge(str(tmp_path), str(tmp_path / "out"), verbose=False)
    con = sqlite3.connect(str(tmp_path / "out" / "corpus-de.db"))
    order = [r[0] for r in con.execute("SELECT key FROM articles ORDER BY rowid")]
    con.close()
    assert order[0] == "Tiger", "the most-viewed article must come first: %r" % order


def test_search_still_works_after_the_popularity_reorder(tmp_path, monkeypatch):
    """The reorder reassigns articles.rowid; the fts rowid link must be built after it.

    Before the fix the FTS was inserted per part and then articles were rewritten, so
    every fts rowid pointed at the wrong article — search returned the wrong titles.
    """
    from slobindex import core
    from slobindex.build import build_corpus as bc

    pages = {
        "Katze": page("Katze", "Die Hauskatze ist ein Raubtier."),
        "Tiger": page("Tiger", "Der Tiger ist eine Grosskatze."),
        "Maus": page("Maus", "Die Maus ist ein Nagetier."),
    }
    monkeypatch.setattr(bc.slobread, "Slob", lambda p: FakeSlob(pages))
    # deliberately make popularity order differ from title/key order
    pop = {"Tiger": 9000, "Maus": 500, "Katze": 1}
    for vol in ("01", "02"):
        # a realistic volume name: lang_of_vol() derives the language from it
        src = tmp_path / ("dewiki-vol-%s.slob" % vol)
        bc.build(str(tmp_path / ("corpus-part-de-vol%s-s1.db" % vol)), [str(src)],
                 "de", verbose=False, popularity=pop)

    out = tmp_path / "out"
    mc.merge(str(tmp_path), str(out), verbose=False)
    (out / "index").mkdir(exist_ok=True)
    (out / "index" / "de.db").write_bytes((out / "corpus-de.db").read_bytes())

    idx = core.Index(data_dir=str(out), links_db=str(out / "links.db"))
    idx.vi = False
    for word, expect in (("Grosskatze", "Tiger"), ("Hauskatze", "Katze"), ("Nagetier", "Maus")):
        hits = core.search(word, "de", 3, index=idx)
        titles = [h["title"] for h in hits]
        assert expect in titles, "%r should find %s, got %r" % (word, expect, titles)
