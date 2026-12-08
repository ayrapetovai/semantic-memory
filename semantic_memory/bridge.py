r"""NDJSON bridge for OpenCode plugins: one request line → one JSON answer line.

Run: python -m semantic_memory.bridge
Requests:
  {"cmd": "ping"}
  {"cmd": "recall", "query": "...", "k": 5, "topic": "...",
   "excludeTopics": ["chat"], "minSim": 0.45}
  {"cmd": "add", "text": "...", "topic": "...", "force": false}
  {"cmd": "reindex", "path": "...", "force": false}
  {"cmd": "decisions_for", "paths": ["src/app.py", "..."]}
  {"cmd": "lint", "apply": false}
  {"cmd": "stats"}
The id field (when supplied) comes back with the answer — the client matches lines.
Errors are {"ok": false, "error": "..."}; a bad line never ends the process.

Facts are rebuilt on every request (incremental by topic hash). The code tree is
NOT hashed on every request: recall/add/stats only read the existing index, and
`reindex` (or the plugin's post-edit hook) refreshes it.
"""

import json
import sys

from . import codeindex, db, facts, search
from .mcp_server import open_db, root

# P5.1: the batch governance query mirrors the review caps — at most this many
# files per call, at most this many decisions per file (mcp_server.REVIEW_MAX_PATHS
# / REVIEW_DECISION_CAP).
DECISIONS_FOR_MAX_PATHS = 10
DECISIONS_FOR_HIT_CAP = 3


def _norm_batch_path(p):
    """The normalization search.decisions_for applies: / separators, no `./`
    and no leading / (the plugin sends project-relative paths)."""
    p = str(p).replace("\\", "/").strip()
    return p[2:] if p.startswith("./") else p.lstrip("/")


def _decisions_for_batch(con, req):
    """P5.1: one batch query for all edited files — the plugin's drift alert.

    Path route only (no symbol), so the code index is not a dependency; the
    bridge opens the DB with scan_code=False for exactly this. A miss is a
    signal, not an error (the P3.1 principle): ungoverned paths simply do not
    appear in `results`, and `checked` reports how many paths were looked at.
    """
    raw = req.get("paths")
    paths = []
    for p in raw if isinstance(raw, list) else []:
        p = _norm_batch_path(p)
        if p and p not in paths:
            paths.append(p)
    paths = paths[:DECISIONS_FOR_MAX_PATHS]
    results = []
    for p in paths:
        view = search.decisions_for(con, path=p, k=DECISIONS_FOR_HIT_CAP)
        if view["total"] > 0:
            results.append({"path": p, "total": view["total"],
                            "hits": view["hits"]})
    return {"results": results, "checked": len(paths)}


def _stats(con):
    return {
        "facts": con.execute("SELECT COUNT(*) FROM fact").fetchone()[0],
        "files": con.execute("SELECT COUNT(*) FROM file").fetchone()[0],
        "symbols": con.execute("SELECT COUNT(*) FROM sym").fetchone()[0],
        "embedded": db.meta_get(con, "embedded") == "1",
        "root": db.meta_get(con, "root") or root(),
    }


def _reindex(con, req):
    sub = req.get("path")
    force = bool(req.get("force"))
    if sub:
        paths = codeindex.index_targets(root(), sub)
        files, symbols, changed = codeindex.index_paths(
            con, root(), paths, force=force)
        removed = []
    else:
        files, symbols, changed, removed = codeindex.index_root(con, root(), force=force)
    return {"files": files, "symbols": symbols, "changed": changed,
            "removed": removed}


def handle(req):
    cmd = req.get("cmd")
    con = open_db(scan_code=False)
    if cmd == "ping":
        return {"ok": True, **_stats(con)}
    if cmd == "recall":
        hits = search.search_facts(
            con, req.get("query", ""), int(req.get("k") or 5),
            req.get("topic"), exclude_topics=req.get("excludeTopics"),
            min_sim=req.get("minSim"))
        return {"facts": hits}
    if cmd == "add":
        result = facts.add_fact(con, req.get("text", ""), req.get("topic"),
                                force=bool(req.get("force")))
        n, changed = facts.rebuild_facts(con)
        return {**result, "facts": n, "changed": changed}
    if cmd == "reindex":
        return _reindex(con, req)
    if cmd == "decisions_for":
        return _decisions_for_batch(con, req)
    if cmd == "lint":
        return facts.lint(con, apply=bool(req.get("apply")))
    if cmd == "stats":
        return _stats(con)
    raise ValueError("unknown command: %s" % cmd)


def serve(stdin=None, stdout=None):
    stdin = stdin or sys.stdin
    stdout = stdout or sys.stdout
    for line in stdin:
        line = line.strip()
        if not line:
            continue
        try:
            req = json.loads(line)
            result = handle(req)
            payload = {"ok": True, **result}
        except Exception as exc:
            payload = {"ok": False, "error": str(exc)}
        try:
            req_id = json.loads(line).get("id")
        except Exception:
            req_id = None
        if req_id is not None:
            payload["id"] = req_id
        stdout.write(json.dumps(payload, ensure_ascii=False) + "\n")
        stdout.flush()


if __name__ == "__main__":
    serve()
