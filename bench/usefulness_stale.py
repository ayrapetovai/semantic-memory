"""Task T4 of bench/usefulness.md: the stale-index flow, mid-session.

Staleness is a property of a long-lived server session: the index is refreshed
when a process opens the database, so a per-batch restart hides it entirely.
This script therefore keeps ONE server process alive and edits the fixture in
the middle:

  1. code_search "serve widget app port"        -> indexes the pre-edit state
  2. the script edits src/service.py            -> the developer, mid-session
     (default port 8080 -> 9090, new metrics() function)
  3. code_search again                          -> stale marker + index_rebuild
  4. index_rebuild(path="src/service.py")       -> P11 async contract: the call
     acknowledges a background start; the driver polls index_stats (the
     documented progress surface) until the indexing line clears, then
     code_search again -> fresh lines, no stale marker
  5. code_search "metrics endpoint"             -> the new symbol is found

Every response is printed as it arrives. The temp fixture copy is removed at
the end; the exit code is 0 when the flow behaved as the scenario expects
(stale marker present after the edit, guidance present, rebuild acknowledged,
post-rebuild search fresh, metrics found). The index_stats polls are progress
reads, not discovery calls — the rubric's 5-call budget counts the discovery
calls only.
"""

import json
import os
import shutil
import subprocess
import sys
import tempfile
import time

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
        # P11: the rebuild runs in a background worker thread; index_stats is
        # the documented progress surface. Poll until the indexing line
        # clears (bounded), then search again — searching mid-rebuild would
        # race the worker instead of testing the flow.
        polls = 0
        deadline = time.time() + 60
        while True:
            step("poll %d" % polls, "index_stats", {})
            if "indexing:" not in state["texts"]["poll %d" % polls]:
                break
            polls += 1
            if time.time() >= deadline:
                break
            time.sleep(1.0)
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
    # P11 async contract: the rebuild acknowledges a background start instead
    # of reporting completion inline; completion is the poll loop's exit.
    started_3 = "started in background" in state["texts"]["3. mid-session rebuild"]
    fresh_4 = ("stale" not in state["texts"]["4. post-rebuild search"]
               and "9090" in state["texts"]["4. post-rebuild search"])
    found_5 = "metrics" in state["texts"]["5. new symbol search"]
    ok = stale_2 and guidance_2 and started_3 and fresh_4 and found_5
    print("verdict: %s (stale=%s guidance=%s started=%s fresh=%s metrics=%s "
          "polls=%d)" % ("PASS" if ok else "FAIL", stale_2, guidance_2,
                         started_3, fresh_4, found_5, polls))
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())