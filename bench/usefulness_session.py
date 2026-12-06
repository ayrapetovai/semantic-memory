"""Batch relay for the usefulness scenario (bench/usefulness.md).

Starts `python -m semantic_memory.mcp` with the child cwd set to the test
root and relays JSON-RPC request lines from stdin to the server, printing
each response line as it arrives. One invocation = one batch: the index
database and memory/*.md persist between invocations, so a scenario can
span several batches (search -> edit file -> stale -> rebuild).

Usage:
  .venv/bin/python bench/usefulness_session.py --new-fixture
      Copies bench/fixtures/usefulness_root to a fresh temp dir (path is
      printed to stderr) and relays the batch against it.
  .venv/bin/python bench/usefulness_session.py <root-dir>
      Relays the batch against an existing root (e.g. the repo itself, or
      the temp dir printed by --new-fixture on an earlier invocation).
"""

import os
import shutil
import subprocess
import sys
import tempfile
import threading

BENCH = os.path.dirname(os.path.abspath(__file__))
FIXTURE = os.path.join(BENCH, "fixtures", "usefulness_root")


def new_fixture_root():
    root = tempfile.mkdtemp(prefix="sm-usefulness-")
    shutil.copytree(FIXTURE, root, dirs_exist_ok=True)
    print(root, file=sys.stderr)
    return root


def main():
    if len(sys.argv) != 2:
        raise SystemExit(__doc__.strip().splitlines()[0])
    arg = sys.argv[1]
    root = new_fixture_root() if arg == "--new-fixture" else os.path.abspath(arg)
    env = dict(os.environ)
    repo = os.path.dirname(BENCH)
    env["PYTHONPATH"] = os.pathsep.join([repo] + [env["PYTHONPATH"]]
                                        if env.get("PYTHONPATH") else [repo])
    proc = subprocess.Popen(
        [sys.executable, "-m", "semantic_memory.mcp"],
        cwd=root, env=env,
        stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True, bufsize=1,
    )

    def pump():
        try:
            for line in sys.stdin:
                if line.strip():
                    proc.stdin.write(line if line.endswith("\n") else line + "\n")
                    proc.stdin.flush()
        finally:
            try:
                proc.stdin.close()
            except BrokenPipeError:
                pass

    thread = threading.Thread(target=pump, daemon=True)
    thread.start()
    for line in proc.stdout:
        sys.stdout.write(line)
    proc.wait(timeout=30)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())