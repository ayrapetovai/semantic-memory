r"""Symbol-index coverage: include/exclude globs, dot-dirs, extra extensions."""

import os
import shutil
import sys
import tempfile
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

import embedstub  # noqa: E402

embedstub.install()

from semantic_memory import codeindex, config, db  # noqa: E402

FILES = {
    "src/app.py": "def alpha():\n    return 1\n",
    "generated/gen.py": "def gamma():\n    return 2\n",
    ".hidden/h.py": "def hidden_sym():\n    return 3\n",
    ".opencode/plugin.py": "def plugin_sym():\n    return 4\n",
    "node_modules/dep.py": "def dep_sym():\n    return 5\n",
}


class CoverageTest(unittest.TestCase):
    def setUp(self):
        self.root = tempfile.mkdtemp()
        self.cwd = os.getcwd()
        os.chdir(self.root)
        for rel, text in FILES.items():
            path = os.path.join(self.root, rel)
            os.makedirs(os.path.dirname(path), exist_ok=True)
            with open(path, "w", encoding="utf-8") as f:
                f.write(text)
        self.con = db.connect(os.path.join(self.root, "index.db"))
        # The coverage knobs are module attributes read at call time, so a
        # test can override them and restore afterwards.
        self._saved = (list(config.INDEX_INCLUDE_RES),
                       list(config.INDEX_EXCLUDE_RES),
                       set(config.ALLOW_DOT_DIRS))

    def tearDown(self):
        (config.INDEX_INCLUDE_RES, config.INDEX_EXCLUDE_RES,
         config.ALLOW_DOT_DIRS) = self._saved
        self.con.close()
        os.chdir(self.cwd)
        shutil.rmtree(self.root, ignore_errors=True)

    def indexed(self):
        return sorted(p for (p,) in self.con.execute("SELECT path FROM file"))

    def test_default_walk_gates(self):
        """Default coverage: dot-dirs and SKIP_DIRS stay out, code stays in."""
        codeindex.index_root(self.con, self.root)
        self.assertEqual([".opencode/plugin.py", "generated/gen.py", "src/app.py"],
                         self.indexed())

    def test_exclude_glob_drops_matching_files(self):
        config.INDEX_EXCLUDE_RES = [config.glob_regex("generated/**")]
        codeindex.index_root(self.con, self.root)
        self.assertNotIn("generated/gen.py", self.indexed())
        self.assertIn("src/app.py", self.indexed())

    def test_include_glob_narrows_the_walk(self):
        config.INDEX_INCLUDE_RES = [config.glob_regex("src/**")]
        codeindex.index_root(self.con, self.root)
        self.assertEqual(["src/app.py"], self.indexed())

    def test_exclude_wins_over_include(self):
        config.INDEX_INCLUDE_RES = [config.glob_regex("src/**")]
        config.INDEX_EXCLUDE_RES = [config.glob_regex("**/app.py")]
        codeindex.index_root(self.con, self.root)
        self.assertEqual([], self.indexed())

    def test_dot_dirs_are_configurable(self):
        codeindex.index_root(self.con, self.root)
        self.assertNotIn(".hidden/h.py", self.indexed())
        config.ALLOW_DOT_DIRS = set(self._saved[2]) | {".hidden"}
        codeindex.index_root(self.con, self.root)
        self.assertIn(".hidden/h.py", self.indexed())

    def test_reindex_purges_newly_uncovered_files(self):
        """Shrinking coverage and reindexing removes files, not just stops adding."""
        codeindex.index_root(self.con, self.root)
        self.assertIn("generated/gen.py", self.indexed())
        config.INDEX_EXCLUDE_RES = [config.glob_regex("generated/**")]
        codeindex.index_root(self.con, self.root)
        self.assertNotIn("generated/gen.py", self.indexed())
        self.assertIn("src/app.py", self.indexed())

    def test_partial_rebuild_respects_coverage(self):
        codeindex.index_root(self.con, self.root)
        config.INDEX_EXCLUDE_RES = [config.glob_regex("generated/**")]
        self.assertEqual([], codeindex.index_targets(self.root, "generated/gen.py"))
        config.INDEX_EXCLUDE_RES = []
        # index_targets returns a realpath'd absolute path (config.safe_path), so
        # normalize the expectation the same way: os.path.join keeps the literal's
        # "/" on Windows while realpath folds every separator to the native one.
        expected = os.path.realpath(os.path.join(self.root, "generated/gen.py"))
        self.assertEqual([expected],
                         codeindex.index_targets(self.root, "generated/gen.py"))

    def test_dot_dirs_note(self):
        saved = config.ALLOW_DOT_DIRS
        try:
            config.ALLOW_DOT_DIRS = {".opencode", ".github"}
            self.assertEqual(
                "Among dot-directories only .github, .opencode are indexed",
                config.dot_dirs_note())
            config.ALLOW_DOT_DIRS = {".github"}
            self.assertEqual(
                "Among dot-directories only .github is indexed",
                config.dot_dirs_note())
            config.ALLOW_DOT_DIRS = set()
            self.assertEqual("No dot-directories are indexed",
                             config.dot_dirs_note())
        finally:
            config.ALLOW_DOT_DIRS = saved

    def test_env_list_and_ext_map_parsers(self):
        os.environ["SEMANTIC_MEMORY_TEST_LIST"] = " a , b ,,c "
        os.environ["SEMANTIC_MEMORY_TEST_EXT"] = "foo=foolang, .bar = barlang"
        try:
            self.assertEqual(["a", "b", "c"],
                             config._env_list("SEMANTIC_MEMORY_TEST_LIST"))
            self.assertEqual(["d"], config._env_list("SEMANTIC_MEMORY_NO_SUCH",
                                                     ["d"]))
            self.assertEqual({".foo": "foolang", ".bar": "barlang"},
                             config._env_ext_map("SEMANTIC_MEMORY_TEST_EXT"))
        finally:
            del os.environ["SEMANTIC_MEMORY_TEST_LIST"]
            del os.environ["SEMANTIC_MEMORY_TEST_EXT"]
        # Set-but-empty means "no entries", not the default.
        os.environ["SEMANTIC_MEMORY_TEST_EMPTY"] = ""
        try:
            self.assertEqual([], config._env_list("SEMANTIC_MEMORY_TEST_EMPTY",
                                                  ["fallback"]))
        finally:
            del os.environ["SEMANTIC_MEMORY_TEST_EMPTY"]

    def test_coverage_note(self):
        saved = (config.INDEX_INCLUDE_GLOBS, config.INDEX_EXCLUDE_GLOBS)
        try:
            config.INDEX_INCLUDE_GLOBS = ["src/**"]
            config.INDEX_EXCLUDE_GLOBS = ["generated/**"]
            self.assertEqual("include: src/**; exclude: generated/**",
                             config.coverage_note())
            config.INDEX_INCLUDE_GLOBS = []
            config.INDEX_EXCLUDE_GLOBS = []
            self.assertEqual("", config.coverage_note())
        finally:
            (config.INDEX_INCLUDE_GLOBS,
             config.INDEX_EXCLUDE_GLOBS) = saved


if __name__ == "__main__":
    unittest.main()