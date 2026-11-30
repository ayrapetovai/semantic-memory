r"""Index location: the XDG cache, the env overrides and GC."""

import hashlib
import os
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

from semantic_memory import config  # noqa: E402


def make_db(path, root, payload="index"):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    con = sqlite3.connect(path)
    try:
        con.execute("CREATE TABLE meta (k TEXT PRIMARY KEY, v TEXT)")
        con.execute("INSERT INTO meta VALUES ('root', ?)", (root,))
        con.execute("CREATE TABLE payload (v TEXT)")
        con.execute("INSERT INTO payload VALUES (?)", (payload,))
        con.commit()
    finally:
        con.close()


def key_of(root):
    return hashlib.sha256(os.path.abspath(root).encode("utf-8")).hexdigest()[:16]


class IndexLocationTest(unittest.TestCase):
    def setUp(self):
        self.env = dict(os.environ)
        self.db = config.DB
        config.DB = None
        self.tmp = tempfile.mkdtemp()
        self.cache = os.path.join(self.tmp, "cache")
        self.root = os.path.join(self.tmp, "project")
        os.makedirs(self.root)
        os.environ["XDG_CACHE_HOME"] = self.cache
        os.environ.pop("SEMANTIC_MEMORY_DB", None)
        os.environ.pop("SEMANTIC_MEMORY_INDEX_DIR", None)

    def tearDown(self):
        config.DB = self.db
        os.environ.clear()
        os.environ.update(self.env)
        shutil.rmtree(self.tmp, ignore_errors=True)

    def run_cli(self, *args):
        env = dict(os.environ)
        env.update({"PYTHONPATH": ROOT, "XDG_CACHE_HOME": self.cache})
        env.pop("SEMANTIC_MEMORY_DB", None)
        env.pop("SEMANTIC_MEMORY_INDEX_DIR", None)
        env.pop("SEMANTIC_MEMORY_ROOT", None)
        env.pop("SEMANTIC_MEMORY_MEMORY_DIR", None)
        return subprocess.run(
            [sys.executable, "-m", "semantic_memory.cli", *args],
            cwd=self.root, env=env, text=True, capture_output=True)

    def test_default_index_is_in_xdg_cache(self):
        expected = os.path.join(self.cache, "semantic-memory", key_of(self.root),
                                key_of(self.root) + ".db")
        self.assertEqual(config.db_path(self.root), expected)
        self.assertEqual(config.index_dir(self.root), os.path.dirname(expected))
        self.assertFalse(os.path.exists(os.path.join(self.root, ".indexes")))
        # Deprecated alias stays importable for old callers.
        self.assertIsInstance(config.INDEX_DIR, str)

    def test_index_dir_override_wins(self):
        custom = os.path.join(self.tmp, "custom-indexes")
        os.environ["SEMANTIC_MEMORY_INDEX_DIR"] = custom
        self.assertEqual(config.index_dir(self.root), custom)
        self.assertTrue(config.db_path(self.root).startswith(custom + os.sep))

    def test_db_override_wins(self):
        shared = os.path.join(self.tmp, "shared.db")
        config.DB = shared
        self.assertEqual(config.db_path(self.root), shared)

    def test_legacy_in_worktree_index_is_ignored(self):
        """A stale .indexes/<hash>.db left by an old version is not read."""
        stale = os.path.join(self.root, ".indexes", key_of(self.root) + ".db")
        make_db(stale, self.root, "old")
        current = config.db_path(self.root)
        self.assertNotEqual(current, stale)
        self.assertFalse(current.startswith(self.root + os.sep))
        self.assertTrue(os.path.exists(stale))

    def test_cli_has_no_migrate_index(self):
        result = self.run_cli("migrate-index")
        self.assertEqual(result.returncode, 1)
        self.assertIn("unknown command", result.stdout)

    def test_gc_collects_orphans_in_the_cache(self):
        orphan = os.path.join(config.index_dir(self.root), "orphan.db")
        make_db(orphan, os.path.join(self.tmp, "gone"))
        result = self.run_cli("gc", "--dry-run", "--root", self.root)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("orphan.db", result.stdout)
        self.assertIn(config.index_dir(self.root), result.stdout)
        self.assertNotIn("legacy", result.stderr)


if __name__ == "__main__":
    unittest.main()
