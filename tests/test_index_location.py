r"""Index location: XDG cache default, legacy fallback, migration and GC."""

import contextlib
import hashlib
import io
import os
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

from semantic_memory import config, migrate  # noqa: E402
import init  # noqa: E402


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


class IndexLocationTest(unittest.TestCase):
    def setUp(self):
        self.env = dict(os.environ)
        self.db = config.DB
        self.warned = set(config._WARNED_LEGACY)
        config.DB = None
        config._WARNED_LEGACY.clear()
        self.tmp = tempfile.mkdtemp()
        self.cache = os.path.join(self.tmp, "cache")
        self.root = os.path.join(self.tmp, "project")
        os.makedirs(self.root)
        os.environ["XDG_CACHE_HOME"] = self.cache
        os.environ.pop("SEMANTIC_MEMORY_DB", None)
        os.environ.pop("SEMANTIC_MEMORY_INDEX_DIR", None)

    def tearDown(self):
        config.DB = self.db
        config._WARNED_LEGACY.clear()
        config._WARNED_LEGACY.update(self.warned)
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
        key = hashlib.sha256(os.path.abspath(self.root).encode("utf-8")).hexdigest()[:16]
        expected = os.path.join(self.cache, "semantic-memory", key, key + ".db")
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

    def test_legacy_fallback_and_one_time_warning(self):
        legacy = config.legacy_db_path(self.root)
        make_db(legacy, self.root)
        self.assertTrue(config.using_legacy(self.root))
        self.assertEqual(config.db_path(self.root), legacy)

        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            config.warn_legacy(self.root)
            config.warn_legacy(self.root)
        output = err.getvalue()
        self.assertEqual(output.count("warning: semantic-memory"), 1)
        self.assertIn("migrate-index --to-xdg", output)

        cache = config.cache_db_path(self.root)
        make_db(cache, self.root)
        self.assertFalse(config.using_legacy(self.root))
        self.assertEqual(config.db_path(self.root), cache)

    def test_migrate_legacy_to_cache(self):
        legacy = config.legacy_db_path(self.root)
        make_db(legacy, self.root, "old")
        source, dest, moved = migrate.migrate_index(self.root)
        self.assertTrue(moved)
        self.assertEqual(source, legacy)
        self.assertEqual(dest, config.cache_db_path(self.root))
        self.assertTrue(os.path.exists(dest))
        self.assertFalse(os.path.exists(legacy))
        self.assertEqual(config.db_path(self.root), dest)
        con = sqlite3.connect(dest)
        try:
            self.assertEqual(con.execute("SELECT v FROM payload").fetchone()[0], "old")
        finally:
            con.close()

    def test_migrate_cache_to_legacy(self):
        cache = config.cache_db_path(self.root)
        make_db(cache, self.root)
        migrate.migrate_index(self.root, to_legacy=True)
        self.assertTrue(os.path.exists(config.legacy_db_path(self.root)))
        self.assertFalse(os.path.exists(cache))
        self.assertEqual(config.db_path(self.root), config.legacy_db_path(self.root))

    def test_migrate_drops_stale_sidecars(self):
        """The destination is rebuilt from the connection, so junk sidecars are not carried."""
        legacy = config.legacy_db_path(self.root)
        cache = config.cache_db_path(self.root)
        make_db(legacy, self.root)
        for suffix in ("-wal", "-shm"):
            with open(legacy + suffix, "wb"):
                pass
        migrate.migrate_index(self.root)
        self.assertFalse(os.path.exists(legacy))
        self.assertFalse(any(os.path.exists(legacy + suffix) for suffix in ("-wal", "-shm")))
        con = sqlite3.connect(cache)
        try:
            self.assertEqual(con.execute("SELECT v FROM payload").fetchone()[0], "index")
            self.assertEqual(con.execute("PRAGMA integrity_check").fetchone()[0], "ok")
        finally:
            con.close()

    def test_migrate_wal_database(self):
        legacy = config.legacy_db_path(self.root)
        cache = config.cache_db_path(self.root)
        os.makedirs(os.path.dirname(legacy), exist_ok=True)
        con = sqlite3.connect(legacy)
        try:
            con.execute("PRAGMA journal_mode=WAL")
            con.execute("CREATE TABLE meta (k TEXT PRIMARY KEY, v TEXT)")
            con.execute("INSERT INTO meta VALUES ('root', ?)", (self.root,))
            con.execute("CREATE TABLE payload (v TEXT)")
            con.execute("INSERT INTO payload VALUES ('wal')")
            con.commit()
        finally:
            con.close()
        migrate.migrate_index(self.root)
        con = sqlite3.connect(cache)
        try:
            self.assertEqual(con.execute("SELECT v FROM payload").fetchone()[0], "wal")
            self.assertEqual(con.execute("PRAGMA journal_mode").fetchone()[0], "wal")
        finally:
            con.close()

    def test_migrate_refuses_existing_destination_without_force(self):
        legacy = config.legacy_db_path(self.root)
        cache = config.cache_db_path(self.root)
        make_db(legacy, self.root, "legacy")
        make_db(cache, self.root, "cache")
        with self.assertRaises(migrate.MigrationError):
            migrate.migrate_index(self.root)
        migrate.migrate_index(self.root, force=True)
        con = sqlite3.connect(cache)
        try:
            self.assertEqual(con.execute("SELECT v FROM payload").fetchone()[0], "legacy")
        finally:
            con.close()

    def test_migrate_requires_unset_overrides(self):
        make_db(config.legacy_db_path(self.root), self.root)
        os.environ["SEMANTIC_MEMORY_INDEX_DIR"] = os.path.join(self.tmp, "override")
        with self.assertRaises(migrate.MigrationError):
            migrate.migrate_index(self.root)
        os.environ.pop("SEMANTIC_MEMORY_INDEX_DIR")
        config.DB = os.path.join(self.tmp, "shared.db")
        with self.assertRaises(migrate.MigrationError):
            migrate.migrate_index(self.root)

    def test_migrate_refuses_live_reader(self):
        legacy = config.legacy_db_path(self.root)
        make_db(legacy, self.root)
        con = sqlite3.connect(legacy)
        try:
            con.execute("BEGIN")
            con.execute("SELECT COUNT(*) FROM meta").fetchone()
            with self.assertRaises(migrate.MigrationError):
                migrate.migrate_index(self.root)
        finally:
            con.rollback()
            con.close()
        self.assertTrue(os.path.exists(legacy))
        self.assertFalse(os.path.exists(config.cache_db_path(self.root)))

    def test_cli_migrate_index(self):
        legacy = config.legacy_db_path(self.root)
        make_db(legacy, self.root)
        result = self.run_cli("migrate-index", "--to-xdg")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("migrate-index:", result.stdout)
        self.assertTrue(os.path.exists(config.cache_db_path(self.root)))
        self.assertFalse(os.path.exists(legacy))

    def test_gc_sees_cache_and_warns_about_legacy(self):
        orphan = os.path.join(config.index_dir(self.root), "orphan.db")
        make_db(orphan, os.path.join(self.tmp, "gone"))
        make_db(config.legacy_db_path(self.root), self.root)
        result = self.run_cli("gc", "--dry-run", "--root", self.root)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("orphan.db", result.stdout)
        self.assertIn(config.index_dir(self.root), result.stdout)
        self.assertIn("legacy in-worktree index", result.stderr)

    def test_init_exclude_index_uses_git_info_exclude(self):
        if not shutil.which("git"):
            self.skipTest("git is not installed")
        subprocess.run(["git", "-C", self.root, "init", "-q"], check=True)
        old = os.environ.get("SEMANTIC_MEMORY_ROOT")
        os.environ["SEMANTIC_MEMORY_ROOT"] = self.root
        try:
            self.assertTrue(init.exclude_index())
            exclude = os.path.join(self.root, ".git", "info", "exclude")
            with open(exclude, encoding="utf-8") as f:
                text = f.read()
            self.assertIn(".indexes/", text)
            self.assertFalse(os.path.exists(os.path.join(self.root, ".gitignore")))
            self.assertTrue(init.exclude_index())
            with open(exclude, encoding="utf-8") as f:
                self.assertEqual(f.read().count(".indexes/"), 1)
            self.assertTrue(init.git_ignores(".indexes/"))
        finally:
            if old is None:
                os.environ.pop("SEMANTIC_MEMORY_ROOT", None)
            else:
                os.environ["SEMANTIC_MEMORY_ROOT"] = old

    def test_init_warning_respects_exclude(self):
        if not shutil.which("git"):
            self.skipTest("git is not installed")
        subprocess.run(["git", "-C", self.root, "init", "-q"], check=True)
        make_db(config.legacy_db_path(self.root), self.root)
        old = os.environ.get("SEMANTIC_MEMORY_ROOT")
        os.environ["SEMANTIC_MEMORY_ROOT"] = self.root
        try:
            err = io.StringIO()
            with contextlib.redirect_stderr(err):
                init.legacy_warning()
            self.assertIn("legacy in-worktree index", err.getvalue())
            self.assertTrue(init.exclude_index())
            err = io.StringIO()
            with contextlib.redirect_stderr(err):
                init.legacy_warning()
            self.assertNotIn("legacy in-worktree index", err.getvalue())
        finally:
            if old is None:
                os.environ.pop("SEMANTIC_MEMORY_ROOT", None)
            else:
                os.environ["SEMANTIC_MEMORY_ROOT"] = old


if __name__ == "__main__":
    unittest.main()
