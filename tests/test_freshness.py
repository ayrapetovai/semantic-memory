r"""Freshness metadata, stale snapshots, single-file reindex and symbol misses."""

import json
import os
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

import embedstub  # noqa: E402

embedstub.install()

import indexwait  # noqa: E402
from semantic_memory import codeindex, db, freshness, mcp_server, search  # noqa: E402


def write(root, rel, text):
    path = os.path.join(root, rel)
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8") as f:
        f.write(text)
    return path


def bump_mtime(path, delta_ns=1_000_000_000):
    st = os.stat(path)
    os.utime(path, ns=(st.st_atime_ns, st.st_mtime_ns + delta_ns))


class FreshnessTest(unittest.TestCase):
    def setUp(self):
        self.root = tempfile.mkdtemp()
        self.cwd = os.getcwd()
        os.chdir(self.root)
        self.con = db.connect(os.path.join(self.root, "index.db"))

    def tearDown(self):
        self.con.close()
        os.chdir(self.cwd)
        shutil.rmtree(self.root, ignore_errors=True)

    def index_root(self):
        return codeindex.index_root(self.con, self.root)

    def test_edit_marks_snapshot_and_file_reindex_heals(self):
        path = write(self.root, "src/mod.py",
                     "def target():\n    return 1\n")
        self.index_root()
        row = self.con.execute(
            "SELECT mtime_ns, indexed_at FROM file WHERE path = 'src/mod.py'"
        ).fetchone()
        self.assertIsNotNone(row[0])
        self.assertTrue(row[1])

        found = search.symbol_by_name(self.con, "target")
        self.assertFalse(found[0]["freshness"]["stale"])
        self.assertNotIn("[stale", mcp_server.call_tool(
            self.con, "symbol", {"name": "target"}))

        old_mtime = os.stat(path).st_mtime_ns
        write(self.root, "src/mod.py",
              "def target():\n    return 2\n\n\n"
              "def helper():\n    return 3\n")
        os.utime(path, ns=(old_mtime + 1_000_000_000,
                           old_mtime + 1_000_000_000))

        found = search.symbol_by_name(self.con, "target")
        self.assertTrue(found[0]["freshness"]["stale"])
        self.assertEqual("mtime_changed", found[0]["freshness"]["reason"])
        stale_text = mcp_server.call_tool(
            self.con, "symbol", {"name": "target", "body": True})
        self.assertIn("[stale: file changed]", stale_text)
        self.assertIn("indexed snapshot; file changed since indexing", stale_text)

        rebuilt = mcp_server.call_tool(
            self.con, "index_rebuild", {"path": "src/mod.py"})
        # P11: the tool is async now — it returns at start; wait for the run
        self.assertIn("index started in background", rebuilt)
        self.assertTrue(indexwait.wait_idle(self.con))
        found = search.symbol_by_name(self.con, "target")
        self.assertFalse(found[0]["freshness"]["stale"])
        body = search.symbol_body(self.con, found[0]["id"])
        self.assertIn("return 2", body["body"])

    def test_stale_results_name_the_rebuild_action(self):
        """Stale rows carry an explicit index_rebuild hint in text and JSON."""
        write(self.root, "src/lib.py", "def target():\n    return 1\n")
        write(self.root, "src/uses.py",
              "from src.lib import target\n\n\n"
              "def user():\n    return target()\n")
        self.index_root()

        # Both files change after indexing.
        write(self.root, "src/lib.py", "def target():\n    return 2\n")
        bump_mtime(os.path.join(self.root, "src", "lib.py"))
        write(self.root, "src/uses.py",
              "from src.lib import target\n\n\n"
              "def user():\n    return target()\n\n\n"
              "def extra():\n    return 0\n")
        bump_mtime(os.path.join(self.root, "src", "uses.py"))

        lib_hint = "index_rebuild(path='src/lib.py')"
        uses_hint = "index_rebuild(path='src/uses.py')"

        # code_search: one hint line per stale file, even with several hits.
        text = mcp_server.call_tool(
            self.con, "code_search", {"query": "target", "useEmbed": False})
        self.assertIn("stale: file changed since index; call " + lib_hint, text)
        self.assertEqual(1, text.count(lib_hint))
        data = json.loads(mcp_server.call_tool(
            self.con, "code_search",
            {"query": "target", "useEmbed": False, "format": "json"}))
        stale = {s["path"]: s for s in data["stale"]}
        self.assertEqual({"path": "src/lib.py", "action": "index_rebuild",
                          "reason": "mtime_changed"}, stale["src/lib.py"])

        # symbol and file_outline on the changed file.
        for tool, args in (("symbol", {"name": "target"}),
                           ("file_outline", {"path": "src/lib.py"})):
            text = mcp_server.call_tool(self.con, tool, args)
            self.assertIn("stale: file changed since index; call " + lib_hint,
                          text)
            data = json.loads(mcp_server.call_tool(
                self.con, tool, dict(args, format="json")))
            self.assertEqual([{"path": "src/lib.py", "action": "index_rebuild",
                               "reason": "mtime_changed"}], data["stale"])

        # callers/references point at the changed caller file.
        for tool in ("callers", "references"):
            text = mcp_server.call_tool(self.con, tool, {"name": "target"})
            self.assertIn(uses_hint, text)
            data = json.loads(mcp_server.call_tool(
                self.con, tool, {"name": "target", "format": "json"}))
            self.assertIn({"path": "src/uses.py", "action": "index_rebuild",
                           "reason": "mtime_changed"}, data["stale"])

        # project_map lists every stale file once.
        data = json.loads(mcp_server.call_tool(
            self.con, "project_map", {"format": "json"}))
        self.assertEqual({"src/lib.py", "src/uses.py"},
                         {s["path"] for s in data["stale"]})
        text = mcp_server.call_tool(self.con, "project_map", {})
        self.assertEqual(1, text.count(lib_hint))
        self.assertEqual(1, text.count(uses_hint))

        # Refreshing mid-session (same connection, no restart) clears hints.
        # The runs are async and the guard refuses a duplicate, so each
        # rebuild must finish before the next one starts.
        mcp_server.call_tool(self.con, "index_rebuild", {"path": "src/lib.py"})
        self.assertTrue(indexwait.wait_idle(self.con))
        mcp_server.call_tool(self.con, "index_rebuild", {"path": "src/uses.py"})
        self.assertTrue(indexwait.wait_idle(self.con))
        text = mcp_server.call_tool(
            self.con, "code_search", {"query": "target", "useEmbed": False})
        self.assertNotIn("call index_rebuild", text)
        data = json.loads(mcp_server.call_tool(
            self.con, "code_search",
            {"query": "target", "useEmbed": False, "format": "json"}))
        self.assertEqual([], data["stale"])

    def test_missing_file_hint_asks_for_full_rebuild(self):
        path = write(self.root, "src/gone.py",
                     "def disappearing():\n    return 1\n")
        self.index_root()
        os.remove(path)

        text = mcp_server.call_tool(self.con, "symbol", {"name": "disappearing"})
        self.assertIn("stale: file missing; call index_rebuild() to refresh",
                      text)
        data = json.loads(mcp_server.call_tool(
            self.con, "symbol", {"name": "disappearing", "format": "json"}))
        self.assertEqual([{"path": "src/gone.py", "action": "index_rebuild",
                           "reason": "missing"}], data["stale"])

    def test_touch_updates_mtime_without_reparsing(self):
        path = write(self.root, "src/touch.py",
                     "def stable():\n    return 1\n")
        self.index_root()
        before = self.con.execute(
            "SELECT mtime_ns, indexed_at FROM file WHERE path = 'src/touch.py'"
        ).fetchone()
        bump_mtime(path)
        files, symbols, changed = codeindex.index_paths(
            self.con, self.root, [path])
        self.assertEqual([], changed)
        self.assertEqual(0, files)
        self.assertEqual(0, symbols)
        after = self.con.execute(
            "SELECT mtime_ns, indexed_at FROM file WHERE path = 'src/touch.py'"
        ).fetchone()
        self.assertNotEqual(before[0], after[0])
        self.assertEqual(before[1], after[1])
        found = search.symbol_by_name(self.con, "stable")
        self.assertFalse(found[0]["freshness"]["stale"])

    def test_deleted_file_marks_symbol_missing_then_rebuild_purges(self):
        path = write(self.root, "src/gone.py",
                     "def disappearing():\n    return 1\n")
        self.index_root()
        os.remove(path)

        found = search.symbol_by_name(self.con, "disappearing")
        self.assertTrue(found[0]["freshness"]["stale"])
        self.assertEqual("missing", found[0]["freshness"]["reason"])
        text = mcp_server.call_tool(
            self.con, "symbol", {"name": "disappearing", "body": True})
        self.assertIn("[stale: file missing]", text)
        self.assertIn("indexed snapshot; file is missing", text)

        self.index_root()
        self.assertEqual([], search.symbol_by_name(self.con, "disappearing"))

    def test_symbol_miss_names_unindexed_file(self):
        write(self.root, "src/old.py", "def old_symbol():\n    return 1\n")
        self.index_root()
        write(self.root, "src/new.py",
              "def brand_new_symbol():\n    return 1\n")

        text = mcp_server.call_tool(
            self.con, "symbol", {"name": "brand_new_symbol"})
        self.assertIn("not in the index", text)
        self.assertIn("src/new.py", text)
        self.assertIn("index_rebuild", text)

        mcp_server.call_tool(
            self.con, "index_rebuild", {"path": "src/new.py"})
        self.assertTrue(indexwait.wait_idle(self.con))
        found = search.symbol_by_name(self.con, "brand_new_symbol")
        self.assertTrue(found)
        self.assertFalse(found[0]["freshness"]["stale"])

    def test_symbol_miss_names_stale_file(self):
        path = write(self.root, "src/stale.py",
                     "def old_symbol():\n    return 1\n")
        self.index_root()
        write(self.root, "src/stale.py",
              "def old_symbol():\n    return 1\n\n\n"
              "def newly_added():\n    return 2\n")
        bump_mtime(path)

        text = mcp_server.call_tool(self.con, "symbol", {"name": "newly_added"})
        self.assertIn("src/stale.py", text)
        self.assertIn("Likely unindexed or stale", text)

    def test_symbol_miss_suggests_near_indexed_name(self):
        write(self.root, "src/calc.py",
              "def calculate_total():\n    return 1\n")
        self.index_root()
        text = mcp_server.call_tool(
            self.con, "symbol", {"name": "calcualte_total"})
        self.assertIn("Nearest indexed symbols", text)
        self.assertIn("calculate_total", text)

    def test_current_schema_survives_reconnect(self):
        path = os.path.join(self.root, "current.db")
        con = db.connect(path)
        try:
            con.execute(
                "INSERT INTO file (path, mtime_ns, indexed_at) VALUES (?, ?, ?)",
                ("current.py", 1, "now"))
            con.commit()
        finally:
            con.close()

        con = db.connect(path)
        try:
            self.assertEqual(
                1, con.execute("SELECT COUNT(*) FROM file").fetchone()[0])
            self.assertEqual(
                db.SCHEMA_VERSION, db.meta_get(con, db.SCHEMA_VERSION_KEY))
        finally:
            con.close()

    def test_old_schema_is_discarded_not_migrated(self):
        path = os.path.join(self.root, "old.db")
        old = sqlite3.connect(path)
        old.execute("CREATE TABLE meta (k TEXT PRIMARY KEY, v TEXT)")
        old.execute("INSERT INTO meta VALUES ('root', ?)", (self.root,))
        old.execute(
            "CREATE TABLE file (path TEXT PRIMARY KEY, lang TEXT, lines INTEGER,"
            " bytes INTEGER, hash TEXT, summary TEXT, imports TEXT)")
        old.execute(
            "INSERT INTO file VALUES ('old.py', 'python', 1, 1, 'x', '', '')")
        old.commit()
        old.close()

        con = db.connect(path)
        try:
            cols = {r[1] for r in con.execute("PRAGMA table_info(file)").fetchall()}
            self.assertIn("mtime_ns", cols)
            self.assertIn("indexed_at", cols)
            self.assertEqual(
                0, con.execute("SELECT COUNT(*) FROM file").fetchone()[0])
            self.assertEqual(
                db.SCHEMA_VERSION, db.meta_get(con, db.SCHEMA_VERSION_KEY))
        finally:
            con.close()

    def test_non_git_root_indexes_without_head(self):
        write(self.root, "src/nogit.py", "def nogit():\n    return 1\n")
        self.index_root()
        self.assertIsNone(db.meta_get(self.con, "index_head"))

    def test_git_head_is_recorded_on_full_index(self):
        if not shutil.which("git"):
            self.skipTest("git is not installed")
        write(self.root, "src/gitfile.py", "def gitfile():\n    return 1\n")
        env = dict(os.environ)
        env.update({"GIT_AUTHOR_NAME": "Test", "GIT_AUTHOR_EMAIL": "t@example.com",
                    "GIT_COMMITTER_NAME": "Test", "GIT_COMMITTER_EMAIL": "t@example.com"})
        subprocess.run(["git", "init", "-q"], cwd=self.root, env=env, check=True)
        subprocess.run(["git", "add", "."], cwd=self.root, env=env, check=True)
        subprocess.run(["git", "commit", "-qm", "initial"], cwd=self.root,
                       env=env, check=True)
        head = subprocess.run(
            ["git", "rev-parse", "HEAD"], cwd=self.root, env=env,
            capture_output=True, text=True, check=True).stdout.strip()
        self.index_root()
        self.assertEqual(head, db.meta_get(self.con, "index_head"))
        self.assertIsNotNone(db.meta_get(self.con, "index_head_time"))

    def test_index_stats_reports_db_and_index_metadata(self):
        write(self.root, "src/one.py", "def one():\n    return 1\n")
        write(self.root, "src/two.py", "def two():\n    return 2\n")
        self.index_root()

        with mock.patch("subprocess.run", side_effect=AssertionError("git called")):
            st = search.stats(self.con)
        self.assertEqual(self.root, st["root"])
        self.assertEqual(os.path.abspath(os.path.join(self.root, "index.db")),
                         st["dbPath"])
        self.assertGreater(st["dbBytes"], 0)
        for key in ("dbBytes", "walBytes", "shmBytes"):
            self.assertIsInstance(st[key], int)
        self.assertIsNone(st["indexHead"])
        self.assertIsNone(st["indexHeadTime"])
        self.assertIsNotNone(st["oldestIndexedAt"])
        self.assertIsNotNone(st["newestIndexedAt"])
        self.assertEqual(0, st["staleFiles"])
        self.assertEqual(0, st["missingFiles"])
        self.assertIsNone(st["unindexedFiles"])
        self.assertIsNone(st["unindexedPaths"])

    def test_index_stats_stale_missing_skipped_and_deep(self):
        one = write(self.root, "src/one.py", "def one():\n    return 1\n")
        two = write(self.root, "src/two.py", "def two():\n    return 2\n")
        self.index_root()
        bump_mtime(one)
        os.remove(two)

        st = search.stats(self.con)
        self.assertEqual(1, st["staleFiles"])
        self.assertEqual(1, st["missingFiles"])
        text = mcp_server.call_tool(self.con, "index_stats", {})
        self.assertIn("freshness: 1 stale · 1 missing; "
                      "call index_rebuild() to refresh", text)

        skipped = search.stats(self.con, freshness=False)
        self.assertIsNone(skipped["staleFiles"])
        self.assertIsNone(skipped["missingFiles"])
        text = mcp_server.call_tool(self.con, "index_stats", {"freshness": False})
        self.assertNotIn("freshness:", text)

        write(self.root, "src/new.py", "def new():\n    return 3\n")
        shallow = search.stats(self.con, deep=False)
        self.assertIsNone(shallow["unindexedFiles"])
        self.assertIsNone(shallow["unindexedPaths"])
        with mock.patch("subprocess.run", side_effect=AssertionError("git called")):
            deep = search.stats(self.con, deep=True)
        self.assertEqual(1, deep["unindexedFiles"])
        self.assertEqual(["src/new.py"], deep["unindexedPaths"])
        text = mcp_server.call_tool(self.con, "index_stats", {"deep": True})
        self.assertIn("unindexed: 1 file(s)", text)

    def test_one_stat_per_unique_file_per_query(self):
        write(self.root, "src/pair.py",
              "def alpha():\n    return 1\n\n\n"
              "def beta():\n    return 2\n")
        self.index_root()
        path = os.path.join(self.root, "src", "pair.py")
        real = freshness._stat
        calls = []

        def counting(path_arg):
            calls.append(os.fspath(path_arg))
            return real(path_arg)

        freshness._stat = counting
        try:
            hits = search.search_symbols(
                self.con, "alpha beta", 5, use_embed=False)
        finally:
            freshness._stat = real
        self.assertGreaterEqual(len(hits), 2)
        self.assertEqual(1, sum(1 for p in calls
                                if os.path.realpath(p) == os.path.realpath(path)))


if __name__ == "__main__":
    unittest.main()
