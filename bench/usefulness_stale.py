"""Task T4 of bench/usefulness.md: the stale-index flow, mid-session.

Staleness is a property of a long-lived server session: the index is refreshed
when a process opens the database, so a per-batch restart hides it entirely.
This script therefore keeps ONE server process alive and edits the fixture in
the middle:

  1. code_search "serve widget app port"        -> indexes the pre-edit state
  2. the script edits src/service.py            -> the developer, mid-session
     (default port 8080 -> 9090, new metrics() function)
  3. code_search again                          -> stale marker + index_rebuild
  4. index_rebuild(path="src/service.py")       -> mid-session refresh
  5. code_search again, then "metrics endpoint" -> fresh lines, no stale marker

Every response is printed as it arrives. The temp fixture copy is removed at
the end; the exit code is 0 when the flow behaved as the scenario expects
(stale marker present in step 3, absent in step 5, metrics found).
"""

import json
import os
import shutil
import subprocess
import sys
import tempfile

BENCH = os.path.dirname(os.path.abspath(__file__))
FIXTURE = os.path.join(BENCH, "fixtures", "usefulness_root")

QUERY = "serve widget app port"


def developer_edit(path):
    with open(path, "r", encoding="utf-8") as fh:
        src = fh.read()
    src = src.replace("port=8080", "port=9090")
    src += ('\n\ndef metrics():\n'
            '    """Return server metrics for the monitoring endpoint."""\n'
            '    return {"uptime_s": 0, "port": 9090}\n')
    with open(path, "w", encoding="utf-8") as fh:
        fh.write(src)


def main():
    root = tempfile.mkdtemp(prefix="sm-usefulness-stale-")
    shutil.copytree(FIXTURE, root, dirs_exist_ok=True)
    print(root, file=sys.stderr)
    env = dict(os.environ)
    repo = os.path.dirname(BENCH)
    env["PYTHONPATH"] = os.pathsep.join(
        [repo] + ([env["PYTHONPATH"]] if env.get("PYTHONPATH") else []))
    proc = subprocess.Popen(
        [sys.executable, "-m", "semantic_memory.mcp"],
        cwd=root, env=env,
        stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True, bufsize=1,
    )
    proc.stdin.write(json.dumps({
        "jsonrpc": "2.0", "id": 1, "method": "initialize",
        "params": {"protocolVersion": "2025-06-10", "capabilities": {},
                   "clientInfo": {"name": "usefulness-stale", "version": "1"}}})
        + "\n")
    proc.stdin.flush()
    proc.stdout.readline()

    state = {"rid": 2, "texts": {}}

    def step(label, name, args):
        proc.stdin.write(json.dumps({
            "jsonrpc": "2.0", "id": state["rid"], "method": "tools/call",
            "params": {"name": name, "arguments": args}}) + "\n")
        proc.stdin.flush()
        state["rid"] += 1
        resp = json.loads(proc.stdout.readline())
        texts = [c["text"] for c in resp.get("result", {}).get("content", [])]
        state["texts"][label] = "\n".join(texts)
        print("### %s" % label, file=sys.stderr)
        for t in texts:
            print(t)
        print(flush=True)

    try:
        step("1. pre-edit search", "code_search", {"query": QUERY, "k": 3})
        developer_edit(os.path.join(root, "src", "service.py"))
        step("2. post-edit search (stale expected)", "code_search",
             {"query": QUERY, "k": 3})
        step("3. mid-session rebuild", "index_rebuild", {"path": "src/service.py"})
        step("4. post-rebuild search", "code_search", {"query": QUERY, "k": 3})
        step("5. new symbol search", "code_search",
             {"query": "metrics endpoint", "k": 3})
    finally:
        try:
            proc.stdin.close()
        except BrokenPipeError:
            pass
        proc.wait(timeout=30)
        shutil.rmtree(root, ignore_errors=True)

    stale_2 = "stale" in state["texts"]["2. post-edit search (stale expected)"]
    guidance_2 = "index_rebuild" in state["texts"]["2. post-edit search (stale expected)"]
    rebuilt_3 = "rebuilt" in state["texts"]["3. mid-session rebuild"]
    fresh_4 = ("stale" not in state["texts"]["4. post-rebuild search"]
               and "9090" in state["texts"]["4. post-rebuild search"])
    found_5 = "metrics" in state["texts"]["5. new symbol search"]
    ok = stale_2 and guidance_2 and rebuilt_3 and fresh_4 and found_5
    print("verdict: %s (stale=%s guidance=%s rebuilt=%s fresh=%s metrics=%s)"
          % ("PASS" if ok else "FAIL", stale_2, guidance_2, rebuilt_3,
             fresh_4, found_5))
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())