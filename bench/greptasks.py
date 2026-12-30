r"""Grep-equivalent task harness: semantic-memory vs rg/grep on one task set (P2.2).

Usage:
    python bench/greptasks.py    # print the comparison report (reporting only)

The CI gates are `bench/test_greptasks.py`. Both tools run against the same
copied fixture tree (`bench/fixtures/grep_root` plus a generated large JSON
file): the MCP side drives the real tool handlers (`mcp_server.call_tool`) with
the fixture root as cwd, the grep side shells out to ripgrep (or GNU grep when
rg is absent). Every task records recall@k and MRR inputs (ordered file list),
false positives, output tokens (~chars/4, no tokenizer dependency), wall
latency, and whether the first call already carries the evidence (no follow-up
symbol/file_read call needed).

The stale group mutates an indexed file after building the index: the symbol
side must flag hits from the changed file, the text side must see the new
content on disk. The crowding group checks that `code_search` ranks the
implementation above a same-named test helper by default.

Fixtures live only where text_search looks by design: `config.SKIP_DIRS`
excludes `memory/` and `vendor/`, so the markdown-memory and large-file
tasks use `docs/` and `data/` instead.
"""

import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time

BENCH = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(BENCH)
sys.path.insert(0, ROOT)

from semantic_memory import codeindex, config, db, mcp_server  # noqa: E402
from bench import score  # noqa: E402

TOP_K = 5  # file-level top k for recall/MRR
# text_search prints `file:line: text` (context lines use `file:line- text`);
# code_search hits print `file:start-end  qual [kind] via=...`; rg/grep print
# `[./]file:line:text`.
MCP_FILE_RE = re.compile(r"^(?P<file>[^:\n]+):(?P<line>\d+)[:\-] ")
HIT_RE = re.compile(r"^(?P<file>\S+?):(?P<a>\d+)-(?P<b>\d+)\s+(?P<qual>\S+)", re.M)
# rg prints `./file` on Linux but `.\file` (backslashes) on Windows — both
# prefix forms must be stripped before the \->/ normalisation in _files_of.
GREP_FILE_RE = re.compile(r"^(?:\./|\.\\)?(?P<file>[^:\n]+):(?P<line>\d+):")


def load_tasks():
    with open(os.path.join(BENCH, "greptasks.json"), encoding="utf-8") as f:
        return json.load(f)


def find_grep():
    """Prefer ripgrep; fall back to GNU grep. None when neither is installed."""
    for tool in ("rg", "grep"):
        if shutil.which(tool):
            return tool
    return None


def write_big_json(root, items=1500):
    """Generate the large non-code fixture (~250 KB): index-invisible, text-visible."""
    data = {"items": [
        {"id": i, "name": "bulk_item_%04d" % i, "payload": "x" * 64,
         "note": "BIGCANARY-9" if i == 777 else None}
        for i in range(items)]}
    path = os.path.join(root, "data", "big.json")
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8") as f:
        json.dump(data, f, indent=1)
    return path


def build_tree(tmp):
    root = os.path.join(tmp, "root")
    shutil.copytree(os.path.join(BENCH, "fixtures", "grep_root"), root)
    write_big_json(root)
    return root


def _files_of(text, pattern):
    files = []
    for line in text.splitlines():
        match = pattern.match(line)
        if match and match.group("file") not in files:
            # rg may print backslash separators on Windows; task expects use "/"
            files.append(match.group("file").replace("\\", "/"))
    return files


def measure(task, out, elapsed, pattern):
    got = _files_of(out, pattern)[:TOP_K]
    expect = task["expect"]
    recall = score.recall_at_k(got, expect, TOP_K)
    return {
        "q": task["id"], "group": task["group"], "expect": expect, "got": got,
        "recall@k": recall,
        "rr": score.reciprocal_rank(got, expect),
        "fp": any(f not in expect for f in got),
        "tokens": len(out) // 4 + 1,
        "latency_s": elapsed,
        "first_call": recall > 0,
        "output": out,
    }


def grep_command(tool, task):
    if tool == "rg":
        cmd = ["rg", "--no-heading", "--line-number", "--color=never"]
        if task.get("hidden"):
            cmd.append("--hidden")
    else:
        cmd = [tool, "--recursive", "--line-number", "--color=never",
               "--binary-files=without-match"]
        if task["mode"] == "regex":
            cmd.append("--extended-regexp")
    if task["mode"] == "literal":
        cmd.append("--fixed-strings")
    cmd += ["-e", task["pattern"], "."]
    return cmd


def run_grep_side(root, tasks, tool, stale):
    rows = []
    for task in tasks:
        start = time.perf_counter()
        proc = subprocess.run(grep_command(tool, task), cwd=root, capture_output=True,
                              text=True, timeout=120)
        elapsed = time.perf_counter() - start
        if proc.returncode not in (0, 1):
            raise RuntimeError("%s failed (%d): %s" % (tool, proc.returncode, proc.stderr))
        rows.append(measure(task, proc.stdout, elapsed, GREP_FILE_RE))
    live = None
    if stale:
        proc = subprocess.run(
            grep_command(tool, {"mode": "literal", "pattern": stale["new_marker"]}),
            cwd=root, capture_output=True, text=True, timeout=120)
        live = "src/app.py" in _files_of(proc.stdout, GREP_FILE_RE)
    return rows, live


def run_mcp_side(root, tasks, tmp, stale, crowding):
    old_cwd = os.getcwd()
    old_memory = config.MEMORY_DIR
    os.chdir(root)  # the MCP root follows the process cwd
    config.MEMORY_DIR = os.path.join(tmp, "memory")
    os.makedirs(config.MEMORY_DIR, exist_ok=True)
    con = db.connect(os.path.join(tmp, "index.db"))
    try:
        codeindex.index_root(con, root)
        rows = []
        for task in tasks:
            args = {"pattern": task["pattern"]}
            if task["mode"] == "regex":
                args["regex"] = True
            if task.get("hidden"):
                args["includeHidden"] = True
            start = time.perf_counter()
            out = mcp_server.call_tool(con, "text_search", args)
            elapsed = time.perf_counter() - start
            rows.append(measure(task, out, elapsed, MCP_FILE_RE))

        stale_result = {"hits": 0, "unflagged": 0, "flagged": False, "text_live": False}
        if stale:
            path = os.path.join(root, stale["file"])
            with open(path, encoding="utf-8") as f:
                text = f.read()
            if stale["old_marker"] not in text:
                raise RuntimeError("fixture lost %r" % stale["old_marker"])
            with open(path, "w", encoding="utf-8") as f:
                f.write(text.replace(stale["old_marker"], stale["new_marker"]))
            out = mcp_server.call_tool(con, "code_search",
                                       {"query": stale["old_marker"], "k": 5})
            hits = [h for h in HIT_RE.finditer(out) if h.group("file") == stale["file"]]
            flagged = "stale:" in out
            stale_result = {"hits": len(hits), "unflagged": 0 if flagged else len(hits),
                            "flagged": flagged, "text_live": False, "output": out}
            live = mcp_server.call_tool(con, "text_search", {"pattern": stale["new_marker"]})
            stale_result["text_live"] = "src/app.py" in _files_of(live, MCP_FILE_RE)

        crowding_result = {"first_file": None, "test_hits": 0}
        if crowding:
            out = mcp_server.call_tool(con, "code_search",
                                       {"query": crowding["query"], "k": 5})
            hit_files = [h.group("file") for h in HIT_RE.finditer(out)]
            crowding_result = {
                "first_file": hit_files[0] if hit_files else None,
                "test_hits": sum(1 for f in hit_files if f.startswith("tests/")),
                "output": out,
            }
        return rows, stale_result, crowding_result
    finally:
        os.chdir(old_cwd)
        config.MEMORY_DIR = old_memory
        con.close()


def run_all(tmp):
    spec = load_tasks()
    root = build_tree(tmp)
    tool = find_grep()
    mcp_rows, stale, crowding = run_mcp_side(root, spec["tasks"], tmp,
                                             spec.get("stale"), spec.get("crowding"))
    grep_rows, grep_live = (None, None)
    if tool:
        grep_rows, grep_live = run_grep_side(root, spec["tasks"], tool, spec.get("stale"))
    return {"tool": tool, "grep_live": grep_live, "mcp": mcp_rows,
            "grep": grep_rows, "stale": stale, "crowding": crowding,
            "crowding_expect": spec.get("crowding", {}).get("expect_first_file")}


def side_summary(rows):
    if not rows:
        return {}
    stats = score.summarize(rows, TOP_K)
    return {
        "tasks": len(rows),
        "recall@k": stats["recall@k"],
        "mrr": stats["mrr"],
        "noise@k": stats["noise@k"],
        "fp_tasks": sum(1 for r in rows if r["fp"]),
        "token_p95": score.p95([r["tokens"] for r in rows]),
        "latency_p95_s": score.p95([r["latency_s"] for r in rows]),
        "first_call": sum(1 for r in rows if r["first_call"]) / len(rows),
    }


def print_report(results):
    tool = results["tool"] or "(no rg/grep on PATH — grep side skipped)"
    print("grep-equivalent tasks: semantic-memory text_search vs %s" % tool)
    print()
    header = ("%-14s %-15s %-5s %8s %6s %8s %8s %9s %s"
              % ("group", "task", "side", "recall@k", "mrr", "noise@k", "tokens",
                 "p95 ms", "1st-call"))
    print(header)
    for side, rows in (("mcp", results["mcp"]), ("grep", results["grep"])):
        if rows is None:
            continue
        for row in rows:
            print("%-14s %-15s %-5s %8.2f %6.2f %8.2f %8d %9.1f %s"
                  % (row["group"], row["q"], side, row["recall@k"], row["rr"],
                     score.noise_rate(row["got"], row["expect"], TOP_K),
                     row["tokens"], row["latency_s"] * 1000,
                     "yes" if row["first_call"] else "no"))
    print()
    for side in ("mcp", "grep"):
        summary = side_summary(results[side])
        if summary:
            print("%s: %s" % (side, summary))
    stale = results["stale"]
    print("stale: code_search hits=%d unflagged=%d flagged=%s | live text: mcp=%s grep=%s"
          % (stale["hits"], stale["unflagged"], stale["flagged"],
             stale["text_live"], results["grep_live"]))
    crowding = results["crowding"]
    print("crowding: first hit file=%s (expected %s), test hits in top-5=%d"
          % (crowding["first_file"], results["crowding_expect"], crowding["test_hits"]))


def main(argv=None):
    tmp = tempfile.mkdtemp(prefix="sm-greptasks-")
    try:
        print_report(run_all(tmp))
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())