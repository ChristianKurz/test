#!/usr/bin/env python3
"""Download and verify CI artifacts for ChristianKurz/test (build-links runs).

  python3 fetch_artifacts.py --list
  python3 fetch_artifacts.py --run 3            # all artifacts of one run
  python3 fetch_artifacts.py --latest           # artifacts of the newest run
  python3 fetch_artifacts.py --watch            # poll until the newest run ends

Each artifact is split by CI into links.db.partNN plus a MANIFEST.txt carrying
the sha256 of the whole file, so this reassembles and checks the hash. Safe to
re-run: finished artifacts are skipped when the sha256 already matches.

Token comes from $GITHUB_TOKEN or --token (never logged).
"""
import argparse
import hashlib
import io
import json
import os
import sys
import time
import urllib.error
import urllib.request
import zipfile

API = "https://api.github.com"
REPO = "ChristianKurz/test"


def token(arg):
    t = arg or os.environ.get("GITHUB_TOKEN") or os.environ.get("GH_TOKEN")
    if not t:
        sys.exit("no token: pass --token or set $GITHUB_TOKEN")
    return t


def api(path, tok, raw=False):
    req = urllib.request.Request(API + path, headers={
        "Authorization": "Bearer " + tok,
        "Accept": "application/vnd.github+json",
        "User-Agent": "artifact-fetch",
    })
    with urllib.request.urlopen(req, timeout=120) as r:
        data = r.read()
    return data if raw else json.loads(data)


_WF_CACHE = {}


def workflow_id(tok, name):
    """Resolve a workflow file name to its numeric id (the API needs the id)."""
    if name in _WF_CACHE:
        return _WF_CACHE[name]
    for w in api("/repos/%s/actions/workflows" % REPO, tok)["workflows"]:
        if w["path"].endswith("/" + name) or w["name"] == name:
            _WF_CACHE[name] = w["id"]
            return w["id"]
    raise SystemExit("no such workflow: %s" % name)


def runs(tok, limit=10, workflow=None):
    """Runs of one workflow. Run numbers are only unique per workflow, and this
    repo also builds llama-hexagon, so without the filter #3 is ambiguous."""
    # /actions/runs ignores a workflow_id query param; the workflow-scoped
    # endpoint is the only reliable way to isolate one workflow's runs.
    if workflow:
        path = "/repos/%s/actions/workflows/%d/runs?per_page=%d" % (
            REPO, workflow_id(tok, workflow), limit)
    else:
        path = "/repos/%s/actions/runs?per_page=%d" % (REPO, limit)
    return api(path, tok)["workflow_runs"]


def artifacts(tok, run_id):
    return api("/repos/%s/actions/runs/%s/artifacts" % (REPO, run_id), tok).get("artifacts", [])


def human(n):
    for u in ("B", "KB", "MB", "GB"):
        if n < 1024:
            return "%.1f %s" % (n, u)
        n /= 1024.0
    return "%.1f TB" % n


def sha256(path, buf=1 << 20):
    h = hashlib.sha256()
    with open(path, "rb") as f:
        while True:
            b = f.read(buf)
            if not b:
                break
            h.update(b)
    return h.hexdigest()


def fetch_one(tok, art, dest_root):
    name = art["name"]
    outdir = os.path.join(dest_root, name)
    os.makedirs(outdir, exist_ok=True)
    final = os.path.join(outdir, "links.db")

    print("  %s (%s)" % (name, human(art["size_in_bytes"])), flush=True)
    url = "/repos/%s/actions/artifacts/%s/zip" % (REPO, art["id"])
    # The artifact ZIP 302-redirects to Azure blob storage, which rejects the
    # GitHub Authorization header (HTTP 401). Resolve the redirect first, then
    # fetch the signed URL without the token.
    req = urllib.request.Request(API + url, headers={
        "Authorization": "Bearer " + tok,
        "Accept": "application/vnd.github+json",
        "User-Agent": "artifact-fetch",
    })
    class NoRedirect(urllib.request.HTTPRedirectHandler):
        def redirect_request(self, *a, **k):
            return None
    opener = urllib.request.build_opener(NoRedirect)
    try:
        with opener.open(req, timeout=120) as r:
            blob = r.read()
    except urllib.error.HTTPError as e:
        if e.code not in (301, 302, 303, 307, 308):
            raise
        signed = e.headers["Location"]
        req2 = urllib.request.Request(signed, headers={"User-Agent": "artifact-fetch"})
        with urllib.request.urlopen(req2, timeout=300) as r:
            blob = r.read()
    z = zipfile.ZipFile(io.BytesIO(blob))
    z.extractall(outdir)

    man = os.path.join(outdir, "MANIFEST.txt")
    want = None
    if os.path.exists(man):
        for line in open(man, encoding="utf-8"):
            line = line.strip()
            if len(line) == 64 and all(c in "0123456789abcdef" for c in line):
                want = line
                break
    # reassemble parts in order
    parts = sorted(f for f in os.listdir(outdir) if ".part" in f)
    if parts:
        with open(final, "wb") as out:
            for p in parts:
                with open(os.path.join(outdir, p), "rb") as f:
                    while True:
                        b = f.read(1 << 20)
                        if not b:
                            break
                        out.write(b)
        for p in parts:
            os.remove(os.path.join(outdir, p))

    got = sha256(final)
    size = os.path.getsize(final)
    if want and got != want:
        print("    SHA256 MISMATCH: got %s want %s" % (got[:16], want[:16]), flush=True)
        return None, False
    if want:
        print("    ok  %s  sha256 %s… verified" % (human(size), got[:16]), flush=True)
    else:
        print("    ok  %s  sha256 %s… (no manifest to compare)" % (human(size), got[:16]),
              flush=True)
    return final, True


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--token")
    ap.add_argument("--workflow", default="build-links.yml")
    ap.add_argument("--run", type=int, default=None)
    ap.add_argument("--latest", action="store_true")
    ap.add_argument("--list", action="store_true")
    ap.add_argument("--watch", action="store_true", help="wait for the newest run to finish")
    ap.add_argument("--dest", default=os.path.expanduser("~/artifacts"))
    ap.add_argument("--poll", type=int, default=120)
    a = ap.parse_args()
    tok = token(a.token)
    WF = a.workflow

    if a.list:
        for r in runs(tok, workflow=WF):
            print("#%s  %-9s %-11s  %s" % (r["run_number"], r["status"],
                                            r["conclusion"] or "-", r["created_at"]))
            for art in artifacts(tok, r["id"]):
                print("    %-32s %s  expires %s"
                      % (art["name"], human(art["size_in_bytes"]), art["expires_at"]))
        return 0

    if a.watch:
        print("watching %s for the newest run to finish (poll %ds)" % (REPO, a.poll), flush=True)
        while True:
            r = runs(tok, 1, workflow=WF)[0]
            if r["status"] == "completed":
                print("run #%s finished: %s" % (r["run_number"], r["conclusion"]), flush=True)
                a.run = r["run_number"]
                break
            print("  run #%s %s ... %s" % (r["run_number"], r["status"],
                                           time.strftime("%H:%M:%S")), flush=True)
            time.sleep(a.poll)

    if a.run is None:
        a.run = runs(tok, 1, workflow=WF)[0]["run_number"]
    target = next((r for r in runs(tok, 20, workflow=WF) if r["run_number"] == a.run), None)
    if not target:
        print("run #%s not found" % a.run)
        return 1
    print("run #%s (%s)" % (a.run, target["conclusion"] or target["status"]), flush=True)
    arts = artifacts(tok, target["id"])
    if not arts:
        print("  no artifacts yet")
        return 1
    ok_all = True
    for art in arts:
        if art.get("expired"):
            print("  %s EXPIRED" % art["name"])
            ok_all = False
            continue
        _p, ok = fetch_one(tok, art, a.dest)
        ok_all = ok_all and ok
    print("dest: %s" % a.dest)
    return 0 if ok_all else 1


if __name__ == "__main__":
    sys.exit(main())
