#!/usr/bin/env python3
"""Tiny read-only browser over a markdown corpus.

  python3 serve_markdown.py --db corpus.db --port 8080 --host 0.0.0.0

Then open http://<phone-ip>:8080/ in a browser on the same network, or
http://127.0.0.1:8080/ on the device itself.

Pages
  /                     search box + index stats
  /search?q=…           BM25-ish search over the `text` column (LIKE + ranking)
  /a/<slug>             the article, markdown rendered to HTML
  /raw/<slug>           the markdown source, as text/plain
  /health               JSON: corpus stats

Read-only by construction: one GET handler, no writes, no auth, no uploads. Bind to
0.0.0.0 only on a network you trust, or keep it on 127.0.0.1 and use `adb forward`.
"""
import argparse
import html
import json
import os
import re
import sqlite3
import sys
import urllib.parse
import zstandard as zstd
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

DB = None
PAGE = """<!doctype html><html><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>{title}</title>
<style>
:root {{ color-scheme: light dark; }}
body {{ font: 16px/1.55 -apple-system, Segoe UI, Roboto, sans-serif; max-width: 46rem;
        margin: 0 auto; padding: 1rem 1.1rem 6rem; }}
a {{ color: #0a58ca; text-decoration: none; }}
a:hover {{ text-decoration: underline; }}
h1,h2,h3 {{ line-height: 1.2; }}
h1 {{ font-size: 1.6rem; border-bottom: 1px solid #8884; padding-bottom: .3rem; }}
h2 {{ font-size: 1.25rem; margin-top: 2rem; }}
table {{ border-collapse: collapse; width: 100%; margin: 1rem 0; font-size: .92rem; }}
td, th {{ border: 1px solid #8884; padding: .3rem .45rem; vertical-align: top; }}
table table {{ font-size: .95em; }}
img {{ max-width: 100%; height: auto; }}
blockquote {{ margin: 1rem 0; padding: .2rem 1rem; border-left: 3px solid #8886; }}
form {{ display: flex; gap: .5rem; margin: 1rem 0; }}
input[type=search] {{ flex: 1; padding: .55rem .7rem; font-size: 1rem; }}
.meta {{ color: #888; font-size: .85rem; }}
.hit {{ margin: 1rem 0; }}
.hit .snippet {{ color: #555; }}
@media (prefers-color-scheme: dark) {{ .hit .snippet {{ color: #aaa; }} body {{ background:#111; color:#ddd; }} a {{ color:#79b8ff; }} }}
</style></head><body>{body}</body></html>"""


_DCTX = {}


def con():
    c = sqlite3.connect("file:%s?mode=ro" % DB, uri=True)
    c.row_factory = sqlite3.Row
    return c


def decompressor(c, lang):
    """zstd context for one language, built once from the corpus' own dictionary."""
    if lang not in _DCTX:
        try:
            row = c.execute("SELECT data FROM dict WHERE lang=? LIMIT 1", (lang,)).fetchone()
        except sqlite3.OperationalError:
            row = None
        _DCTX[lang] = zstd.ZstdDecompressor(
            dict_data=zstd.ZstdCompressionDict(row[0]) if row else None
        )
    return _DCTX[lang]


def get_article(slug):
    c = con()
    try:
        # Accept the decoded slug, the escaped one, and the space form: links in the
        # corpus and typed URLs arrive in all three shapes.
        tries = []
        for v in (slug, urllib.parse.unquote(slug), urllib.parse.unquote(slug).replace("_", " ")):
            if v and v not in tries:
                tries.append(v)
        r = None
        for v in tries:
            r = c.execute(
                "SELECT key, slug, lang, md FROM articles WHERE slug=? OR key=? LIMIT 1", (v, v)
            ).fetchone()
            if r:
                break
        if not r:
            r = c.execute(
                "SELECT key, slug, lang, md FROM articles WHERE key=? COLLATE NOCASE LIMIT 1", (tries[0],)
            ).fetchone()
        md = decompressor(c, r["lang"]).decompress(r["md"], max_output_size=16 << 20) if r else None
    finally:
        c.close()
    if not r:
        return None
    md = (md or b"").decode("utf-8", "replace")
    return {"key": r["key"], "slug": r["slug"], "md": md}


def stats():
    c = con()
    try:
        n, hb, mb, zb = c.execute(
            "SELECT count(*), sum(html_bytes), sum(md_bytes), sum(length(md)) FROM articles"
        ).fetchone()
        return {
            "articles": n or 0,
            "html_mb": round((hb or 0) / 1e6, 1),
            "md_mb": round((mb or 0) / 1e6, 1),
            "zstd_mb": round((zb or 0) / 1e6, 1),
        }
    finally:
        c.close()


def search(q, limit=30):
    c = con()
    try:
        # The corpus has no FTS table: LIKE over text is enough for a viewer, and
        # ranking by where the term appears is a cheap proxy for relevance.
        like = "%" + q.replace("%", "").replace("_", "") + "%"
        rows = c.execute(
            "SELECT key, slug, substr(text,1,2400) AS t FROM articles "
            "WHERE key LIKE ? OR text LIKE ? ORDER BY length(text) ASC LIMIT ?",
            (like, like, limit * 3),
        ).fetchall()
    finally:
        c.close()
    ql = q.casefold()
    hits = []
    for r in rows:
        t = r["t"] or ""
        good = r["key"].casefold() == ql or r["key"].casefold().startswith(ql)
        i = t.casefold().find(ql)
        snip = t[max(0, i - 90): i + 260].strip() if i >= 0 else t[:240].strip()
        hits.append((0 if good else 1, r["key"], r["slug"], snip))
    hits.sort(key=lambda h: (h[0], -len(h[3])))
    return hits[:limit]


def render_markdown(md):
    """Markdown -> HTML. Uses the stdlib if the third-party renderer is absent."""
    try:
        import markdown  # python-markdown
        return markdown.markdown(md, extensions=["tables", "fenced_code", "toc"])
    except ImportError:
        pass
    return _fallback(md)


def _fallback(md):
    """Minimal renderer: headings, paragraphs, lists, tables, links, images, bold/italic."""
    out, in_list = [], False
    lines = md.split("\n")
    i = 0
    while i < len(lines):
        ln = lines[i]
        if not ln.strip():
            if in_list:
                out.append("</ul>")
                in_list = False
            i += 1
            continue
        m = re.match(r"^(#{1,6})\s+(.*)$", ln)
        if m:
            if in_list:
                out.append("</ul>")
                in_list = False
            lvl = len(m.group(1))
            out.append("<h%d>%s</h%d>" % (lvl, _inline(html.escape(m.group(2))), lvl))
            i += 1
            continue
        if ln.lstrip().startswith("|"):
            rows = []
            while i < len(lines) and lines[i].lstrip().startswith("|"):
                cells = [c.strip() for c in lines[i].strip().strip("|").split("|")]
                if not all(re.fullmatch(r":?-{2,}:?", c) for c in cells if c):
                    rows.append(cells)
                i += 1
            if rows:
                out.append("<table>")
                out.append("<tr>" + "".join("<th>%s</th>" % _inline(html.escape(c)) for c in rows[0]) + "</tr>")
                for r in rows[1:]:
                    out.append("<tr>" + "".join("<td>%s</td>" % _inline(html.escape(c)) for c in r) + "</tr>")
                out.append("</table>")
            continue
        if re.match(r"^\s*[-*]\s+", ln):
            if not in_list:
                out.append("<ul>")
                in_list = True
            item = re.sub(r"^\s*[-*]\s+", "", ln)
            out.append("<li>%s</li>" % _inline(html.escape(item)))
            i += 1
            continue
        if in_list:
            out.append("</ul>")
            in_list = False
        out.append("<p>%s</p>" % _inline(html.escape(ln)))
        i += 1
    if in_list:
        out.append("</ul>")
    return "\n".join(out)


def _inline(s):
    s = re.sub(r"!\[([^\]]*)\]\(([^)\s]+)[^)]*\)", r'<img alt="\1" src="\2">', s)
    s = re.sub(r"\[([^\]]+)\]\(([^)\s]+)[^)]*\)", r'<a href="/resolve?t=\2">\1</a>', s)
    s = re.sub(r"\*\*([^*]+)\*\*", r"<b>\1</b>", s)
    s = re.sub(r"(?<!\*)\*([^*]+)\*(?!\*)", r"<i>\1</i>", s)
    return s


class H(BaseHTTPRequestHandler):
    server_version = "mdviewer/1.0"

    def _send(self, code, body, ctype="text/html; charset=utf-8"):
        b = body.encode("utf-8") if isinstance(body, str) else body
        self.send_response(code)
        self.send_header("content-type", ctype)
        self.send_header("content-length", str(len(b)))
        self.send_header("cache-control", "no-store")
        self.end_headers()
        self.wfile.write(b)

    def _page(self, title, body):
        self._send(200, PAGE.format(title=html.escape(title), body=body))

    def do_GET(self):
        u = urllib.parse.urlsplit(self.path)
        p, qs = u.path, urllib.parse.parse_qs(u.query)
        try:
            if p == "/health":
                return self._send(200, json.dumps(stats()), "application/json")
            if p == "/":
                s = stats()
                return self._page(
                    "markdown corpus",
                    "<h1>offline wikipedia (markdown)</h1>"
                    '<form action="/search" method="get"><input type="search" name="q" '
                    'placeholder="search…" autofocus><button>go</button></form>'
                    '<p class="meta">%d articles · %.1f MB markdown (zstd: %.1f MB) from %.1f MB html</p>'
                    % (s["articles"], s["md_mb"], s["zstd_mb"], s["html_mb"]),
                )
            if p == "/search":
                q = (qs.get("q") or [""])[0].strip()
                if not q:
                    return self._send(302, "", "text/plain")
                hits = search(q)
                body = ['<form action="/search" method="get"><input type="search" name="q" value="%s">'
                        "<button>go</button></form>" % html.escape(q)]
                body.append('<p class="meta">%d hit(s)</p>' % len(hits))
                for _r, key, slug, snip in hits:
                    body.append('<div class="hit"><a href="/a/%s">%s</a><div class="snippet">%s</div></div>'
                                % (urllib.parse.quote(slug or key), html.escape(key), html.escape(snip)))
                return self._page("search: " + q, "".join(body))
            if p.startswith("/a/"):
                slug = urllib.parse.unquote(p[3:])
                a = get_article(slug)
                if not a:
                    return self._page("not found", "<h1>not found</h1><p><a href='/'>back</a></p>")
                return self._page(
                    a["key"],
                    "<p class='meta'><a href='/'>index</a> · <a href='/raw/%s'>markdown source</a></p>%s"
                    % (urllib.parse.quote(a["slug"] or a["key"]), render_markdown(a["md"])),
                )
            if p.startswith("/raw/"):
                slug = urllib.parse.unquote(p[5:])
                a = get_article(slug)
                if not a:
                    return self._send(404, "not found", "text/plain; charset=utf-8")
                return self._send(200, a["md"], "text/plain; charset=utf-8")
            if p == "/resolve":
                # internal links in the dump are relative slugs; send the browser to the article
                t = (qs.get("t") or [""])[0]
                t = urllib.parse.unquote(t).split("#")[0]
                if t.startswith("http"):
                    return self._send(302, "", "text/plain") if False else self._send(403, "external", "text/plain")
                return self._send(302, "", "text/plain")
            return self._send(404, "not found", "text/plain")
        except BrokenPipeError:
            pass
        except Exception as e:
            self._send(500, "error: %s" % e, "text/plain")

    def log_message(self, fmt, *args):
        sys.stderr.write("%s %s\n" % (self.address_string(), fmt % args))


def main():
    global DB
    ap = argparse.ArgumentParser()
    ap.add_argument("--db", default="corpus.db")
    ap.add_argument("--port", type=int, default=8080)
    ap.add_argument("--host", default="127.0.0.1")
    a = ap.parse_args()
    DB = a.db
    if not os.path.exists(DB):
        sys.exit("no such db: %s" % DB)
    srv = ThreadingHTTPServer((a.host, a.port), H)
    print("serving %s on http://%s:%d/  (%s)" % (DB, a.host, a.port, stats()), flush=True)
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
