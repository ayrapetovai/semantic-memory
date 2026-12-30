r"""P11: index observability — progress key, async rebuild, error record.

Every test here stubs embed.embed (no model, no fastembed inference): the
phase under test is the run machinery — the meta.index_progress key, the
single-runner guard, the background thread's lifecycle — not the vectors.
Acceptance criteria 1-5 of PLAN.md P11 map onto the test methods below.
"""

import json
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest import mock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

import embedstub  # noqa: E402

embedstub.install()

import indexwait  # noqa: E402
from semantic_memory import codeindex, config, db, embed, mcp_server  # noqa: E402


def write(root, rel, text):
    path = os.path.join(root, rel)
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8") as f:
        f.write(text)
    return path


def dead_pid():
    """A pid whose process has exited: spawn a do-nothing interpreter."""
    proc = subprocess.Popen([sys.executable, "-c", "pass"])
    proc.wait()
    return proc.pid


class ObservabilityTestBase(unittest.TestCase):
    def setUp(self):
        self.root = tempfile.mkdtemp()
        self.cwd = os.getcwd()
        os.chdir(self.root)
        # facts_add appends bullets to config.MEMORY_DIR, which is fixed at
        # import time (the repo root under unittest): point it at the test
        # root so a smoke fact never lands in the real memory/
        self._memory_dir = config.MEMORY_DIR
        config.MEMORY_DIR = os.path.join(self.root, "memory")
        self.db_path = os.path.join(self.root, "index.db")
        self.con = db.connect(self.db_path)
        # a second connection: the run's writes must be visible from outside
        # the connection that started it (WAL, decision 1)
        self.reader = db.connect(self.db_path)

    def tearDown(self):
        config.MEMORY_DIR = self._memory_dir
        self.con.close()
        self.reader.close()
        os.chdir(self.cwd)
        shutil.rmtree(self.root, ignore_errors=True)

    def corpus(self, n):
        for i in range(n):
            write(self.root, "src/f%03d.py" % i,
                  "def sym_%03d():\n    return %d\n" % (i, i))
        return list(codeindex.iter_code(self.root))


class ProgressKeyTest(ObservabilityTestBase):
    """Criterion 1: the key appears mid-run, advances, and clears on completion."""

    def test_key_advances_mid_run_and_clears(self):
        paths = self.corpus(130)  # > 1 chunk at EMBED_CHUNK=128
        seen = []

        def watching(texts):
            prog, live = codeindex.progress_read(self.reader)
            seen.append((prog, live))
            return None

        with mock.patch.object(embed, "embed", new=watching):
            files, _symbols, _changed = codeindex.index_paths(
                self.con, self.root, paths, publish=True)
        self.assertEqual(130, files)
        self.assertEqual(2, len(seen))  # 130 texts -> chunks [0:128], [128:130]
        first, second = seen
        self.assertTrue(first[1])  # this process is the run: the pid is live
        self.assertEqual(0, first[0]["done_files"])
        self.assertEqual(130, first[0]["total_files"])
        self.assertGreater(second[0]["done_files"], 0)
        self.assertLess(second[0]["done_files"], 130)
        self.assertEqual(os.getpid(), second[0]["pid"])
        prog, live = codeindex.progress_read(self.reader)
        self.assertIsNone(prog)
        self.assertFalse(live)

    def test_interrupted_run_keeps_key_and_resumes_by_hash(self):
        paths = self.corpus(130)
        calls = []

        def flaky(texts):
            calls.append(len(texts))
            if len(calls) == 2:
                raise RuntimeError("embed died mid-run")
            return None

        with mock.patch.object(embed, "embed", new=flaky):
            with self.assertRaises(RuntimeError):
                codeindex.index_paths(self.con, self.root, paths,
                                      publish=True)
        # the key persists with the run's pid — an interrupted run is visible
        prog, live = codeindex.progress_read(self.reader)
        self.assertIsNotNone(prog)
        self.assertTrue(live)
        self.assertLess(prog["done_files"], 130)
        # a dead pid makes the very same key stale, not live
        db.meta_set(self.reader, codeindex.PROGRESS_KEY,
                    json.dumps(dict(prog, pid=dead_pid())))
        self.reader.commit()
        prog2, live2 = codeindex.progress_read(self.reader)
        self.assertIsNotNone(prog2)
        self.assertFalse(live2)
        # resume: committed files are skipped by hash (P9), the rest lands
        with mock.patch.object(embed, "embed", new=lambda texts: None):
            files, symbols, _changed = codeindex.index_paths(
                self.con, self.root, paths, publish=True)
        # resume semantics: this run wrote only the missing chunk (2 files);
        # the table holds the whole corpus, committed chunks + resume
        self.assertEqual(2, files)
        self.assertEqual(2, symbols)
        rows = self.reader.execute("SELECT COUNT(*) FROM file").fetchone()[0]
        self.assertEqual(130, rows)
        prog3, _live3 = codeindex.progress_read(self.reader)
        self.assertIsNone(prog3)

    def test_stats_fields_when_idle(self):
        """Criterion 2 (idle half): indexing/indexingElapsedS/indexError are null."""
        stats = mcp_server.call_tool(self.reader, "index_stats",
                                     {"format": "json"})
        data = json.loads(stats)
        self.assertIsNone(data["indexing"])
        self.assertIsNone(data["indexingElapsedS"])
        self.assertIsNone(data["indexError"])


class AsyncRebuildTest(ObservabilityTestBase):
    """Criteria 2 and 4: started-immediately, guard, stats fields, tool ceiling."""

    def test_started_guard_and_progress_visible(self):
        write(self.root, "src/a.py", "def a():\n    return 1\n")
        write(self.root, "src/b.py", "def b():\n    return 2\n")
        release = threading.Event()
        entered = threading.Event()

        def blocking(texts):
            entered.set()
            release.wait(10)
            return None

        with mock.patch.object(embed, "embed", new=blocking):
            data = json.loads(mcp_server.call_tool(
                self.con, "index_rebuild", {"format": "json"}))
            self.assertTrue(data["started"])
            self.assertEqual(2, data["files"])
            self.assertTrue(entered.wait(5), "worker never reached embed")
            # the tool returned while the run is still blocked: async
            second = json.loads(mcp_server.call_tool(
                self.con, "index_rebuild", {"format": "json"}))
            self.assertFalse(second["started"])
            self.assertIn("already indexing", second["message"])
            self.assertIsNotNone(second.get("indexing"))
            # index_stats from a second connection sees the in-flight run
            stats = json.loads(mcp_server.call_tool(
                self.reader, "index_stats", {"format": "json"}))
            self.assertIsNotNone(stats["indexing"])
            self.assertIsNotNone(stats["indexingElapsedS"])
            self.assertIn("embedProvider", stats)
            text = mcp_server.call_tool(self.reader, "index_stats", {})
            self.assertIn("indexing:", text)
            release.set()
        self.assertTrue(indexwait.wait_idle(self.reader))
        stats = json.loads(mcp_server.call_tool(
            self.reader, "index_stats", {"format": "json"}))
        self.assertIsNone(stats["indexing"])
        rows = self.reader.execute("SELECT COUNT(*) FROM file").fetchone()[0]
        self.assertEqual(2, rows)

    def test_failed_run_records_error_and_next_run_clears_it(self):
        write(self.root, "src/a.py", "def a():\n    return 1\n")

        def boom(texts):
            raise RuntimeError("model exploded")

        stats = None
        with mock.patch.object(embed, "embed", new=boom):
            data = json.loads(mcp_server.call_tool(
                self.con, "index_rebuild", {"format": "json"}))
            self.assertTrue(data["started"])
            deadline = time.monotonic() + 10
            while time.monotonic() < deadline:
                stats = json.loads(mcp_server.call_tool(
                    self.reader, "index_stats", {"format": "json"}))
                if stats.get("indexError"):
                    break
                time.sleep(0.01)
        self.assertIsNotNone(stats)
        self.assertIn("model exploded", stats["indexError"]["message"])
        prog, _live = codeindex.progress_read(self.reader)
        self.assertIsNone(prog)  # no zombie progress key after a failure
        text = mcp_server.call_tool(self.reader, "index_stats", {})
        self.assertIn("last index run failed", text)
        # a new run starts clean: the recorded error is dropped at start
        with mock.patch.object(embed, "embed", new=lambda texts: None):
            mcp_server.call_tool(self.con, "index_rebuild", {"format": "json"})
            self.assertTrue(indexwait.wait_idle(self.reader))
        stats = json.loads(mcp_server.call_tool(
            self.reader, "index_stats", {"format": "json"}))
        self.assertIsNone(stats["indexError"])

    def test_tool_count_stays_twenty(self):
        """Criterion 2: the observability grew fields, not the tool list."""
        self.assertEqual(20, len(mcp_server.TOOLS))


class TwoWriterSmokeTest(ObservabilityTestBase):
    """Criterion 5: a chunked run in flight does not lock out other writers."""

    def test_facts_add_during_chunked_run(self):
        self.corpus(40)
        # tiny chunks -> many commits -> realistic lock interleaving
        with mock.patch.object(config, "EMBED_CHUNK", 4):
            data = json.loads(mcp_server.call_tool(
                self.con, "index_rebuild", {"format": "json"}))
            self.assertTrue(data["started"])
            for i in range(5):
                text = mcp_server.call_tool(
                    self.reader, "facts_add",
                    {"text": "two-writer smoke fact number %d" % i,
                     "topic": "smoke"})
                self.assertNotIn("error", text)
            self.assertTrue(indexwait.wait_idle(self.reader))
        files = self.reader.execute("SELECT COUNT(*) FROM file").fetchone()[0]
        self.assertEqual(40, files)
        facts = self.reader.execute(
            "SELECT COUNT(*) FROM fact WHERE topic = 'smoke'").fetchone()[0]
        self.assertGreaterEqual(facts, 1)


if __name__ == "__main__":
    unittest.main()
