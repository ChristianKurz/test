"""Keep every test pointed at throwaway fixtures, never at the real 5 GB index."""

from __future__ import annotations

import pytest

from . import fixtures


@pytest.fixture
def data_root(tmp_path, monkeypatch):
    """A temp SLOBINDEX_DATA root with one tiny index, so core never sees the real one."""
    root = tmp_path / "data"
    (root / "index").mkdir(parents=True)
    fixtures.make_index(str(root / "index" / "de.db"))

    from slobindex import core

    monkeypatch.setattr(core, "INDEX_DIR", str(root / "index"))
    monkeypatch.setattr(core, "DIRS", [str(root / "index")])
    monkeypatch.setattr(core, "_slobs", {})
    # _links_db() prefers $LINKS_DB and then ~/<lang>/links.db, so patching the
    # constant is not enough: a test would hit the real 4.8 GB graph (4 s per query).
    monkeypatch.setattr(core, "LINKS_DB", str(root / "links.db"))
    monkeypatch.delenv("LINKS_DB", raising=False)
    monkeypatch.setenv("HOME", str(tmp_path))
    # The vector index lives outside the package (index/vec + vec.db) and loads the
    # real 325 MB store: tests must never touch it, and title+BM25 is plenty here.
    monkeypatch.setattr(core, "_vi", False)
    return root


@pytest.fixture
def corpus(data_root):
    return fixtures.make_corpus(str(data_root / "corpus.db"))
