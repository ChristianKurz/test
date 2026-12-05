"""Warm worker: one JSON request per line on stdin, one response per line on stdout."""
import json
import os
import sys

from .core import available_langs, get, search
from .hints import hints
from .langs import langs


def _handle(req):
    """One request dict -> one response dict (used by serve)."""
    cmd = req.get("cmd")
    lang = req.get("lang")
    if cmd == "ping":
        return {"ok": True, "pid": os.getpid(), "langs": available_langs()}
    if cmd == "langs":
        return langs()
    if cmd == "search":
        if lang and lang not in available_langs():
            return {"error": "no_index", "lang": lang, "available": available_langs()}
        return search(
            str(req.get("query", "")),
            lang,
            int(req.get("n", 5)),
            use_vectors=bool(req.get("vec", True)),
        )
    if cmd == "get":
        r = get(str(req.get("title", "")), lang, int(req.get("max_chars", 8000)),
                section=req.get("section"), query=req.get("query"))
        return r or {"error": "not_found"}
    if cmd == "hints":
        r = hints(str(req.get("title", "")), lang)
        return r or {"error": "not_found"}
    return {"error": "unknown_cmd", "cmd": cmd}


def serve():
    """Stay-resident worker: one JSON request per stdin line, one response per stdout line.

    Saves the ~0.4 s interpreter + import per call and keeps the BKL set, the open index
    connections' page cache and the embedder warm across a session.
    """
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        try:
            req = json.loads(line)
        except ValueError as e:
            print(json.dumps({"error": "bad_json", "detail": str(e)}), flush=True)
            continue
        if req.get("cmd") == "quit":
            print(json.dumps({"ok": True}), flush=True)
            return
        try:
            resp = _handle(req)
        except Exception as e:  # never die on one bad request
            resp = {"error": "exception", "detail": "%s: %s" % (type(e).__name__, e)}
        print(json.dumps(resp, ensure_ascii=False), flush=True)