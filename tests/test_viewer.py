"""The viewer's image fallback: three layers, each one a user-visible behaviour."""

from __future__ import annotations

from slobindex.viewer import serve_markdown as sm

REMOTE = "http://thumb.wikimedia.org/wikipedia/commons/thumb/e/ea/X.svg/40px-X.svg.png"


def test_no_image_db_leaves_urls_alone(monkeypatch):
    monkeypatch.setattr(sm, "IMAGES", None)
    monkeypatch.setattr(sm, "_KEYS", None)
    html = '<img src="%s">' % REMOTE
    assert sm.rewrite_images(html) == html


def test_cached_image_is_rewritten(monkeypatch, tmp_path):
    import sqlite3

    db = tmp_path / "images.db"
    con = sqlite3.connect(db)
    con.execute("CREATE TABLE images(url_key TEXT PRIMARY KEY, url, mime, width, height, bytes)")
    con.execute(
        "INSERT INTO images VALUES(?,?,?,?,?,?)",
        (sm._img_key(REMOTE), REMOTE, "image/png", 40, 0, b"x"),
    )
    con.commit()
    con.close()
    monkeypatch.setattr(sm, "IMAGES", str(db))
    monkeypatch.setattr(sm, "_KEYS", None)
    out = sm.rewrite_images('<img src="%s">' % REMOTE)
    assert out.startswith('<img src="/img/')
    assert "?u=" in out          # the remote URL rides along for the fallback


def test_uncached_image_stays_remote(monkeypatch, tmp_path):
    import sqlite3

    db = tmp_path / "images.db"
    con = sqlite3.connect(db)
    con.execute("CREATE TABLE images(url_key TEXT PRIMARY KEY, url, mime, width, height, bytes)")
    con.commit()
    con.close()
    monkeypatch.setattr(sm, "IMAGES", str(db))
    monkeypatch.setattr(sm, "_KEYS", None)
    html = '<img src="%s">' % REMOTE
    assert sm.rewrite_images(html) == html


def test_canonical_key_ignores_size_and_query():
    a = sm._img_key("http://thumb.wikimedia.org/wikipedia/commons/thumb/e/ea/X.svg/40px-X.svg.png?utm_source=a")
    b = sm._img_key("http://thumb.wikimedia.org/wikipedia/commons/thumb/e/ea/X.svg/330px-X.svg.png")
    assert a == b
