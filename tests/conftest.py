"""Keep every test pointed at throwaway fixtures, never at the real 5 GB index."""

from __future__ import annotations

import pytest

from . import fixtures


@pytest.fixture
def data_root(tmp_path, monkeypatch):
    """A temp Index with one tiny index, so tests never touch the real data.

    Before the Index object, tests monkeypatched module globals (INDEX_DIR, DIRS,
    _slobs, _vi, _ART_CACHE, _DCTX); constructing an isolated Index and passing it
    explicitly is the point of the refactor: no two tests can share cache state.
    """
    root = tmp_path / "data"
    (root / "index").mkdir(parents=True)
    fixtures.make_index(str(root / "index" / "de.db"))

    from slobindex import core

    idx = core.Index(data_dir=str(root), links_db=str(root / "links.db"), slob_dir=str(root))
    # the vector store lives outside the package and loads a 325 MB file; disable it
    # for tests — title + BM25 is plenty, and it must never open the real index.
    idx.vi = False
    # _links_db() prefers $LINKS_DB then ~/<lang>/links.db; isolate both.
    monkeypatch.delenv("LINKS_DB", raising=False)
    monkeypatch.setenv("HOME", str(tmp_path))
    return idx


@pytest.fixture
def corpus(tmp_path):
    return fixtures.make_corpus(str(tmp_path / "corpus.db"))
