r"""Substring filters treat the LIKE wildcards as literal characters.

`_` is a single-character wildcard in SQLite LIKE and `%` broadens the pattern, so
an unescaped filter matched unrelated files (`semantic_memory/` matched
`semanticXmemory/`). Every filter built from user input goes through
`search.like_contains` or `search.like_prefix`; the patterns in `facts.py` and
`codeindex.py` are literal constants with no user part.
"""

import os
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

_TMP = tempfile.mkdtemp()
os.environ["SEMANTIC_MEMORY_DB"] = os.path.join(_TMP, "index.db")

import embedstub  # noqa: E402

embedstub.install()

from semantic_memory import codeindex, db, facts, mcp_server, search  # noqa: E402

LOADER = '''"""Loader."""


def load_data(path):
    """Read rows."""
    return open(path, encoding="utf-8").read()
'''

VARIANTS = '''"""Two names that differ only by an underscore."""


def a_b():
    """Name with a literal underscore."""
    return 1


def axb():
    """Name an unescaped `_` filter would also match."""
    return 2
'''


class LikeFilterTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        # re-set at run time, not just at import: discover imports every
        # module before running any, and a later module's import-time write
        # would otherwise point this class at another module's database
        os.environ["SEMANTIC_MEMORY_DB"] = os.path.join(_TMP, "index.db")
        os.makedirs(os.path.join(_TMP, "src"))
        for name, text in (("a_b.py", LOADER), ("axb.py", LOADER),
                           ("variants.py", VARIANTS)):
            with open(os.path.join(_TMP, "src", name), "w", encoding="utf-8") as f:
                f.write(text)
        cls._cwd = os.getcwd()
        os.chdir(_TMP)
        cls.con = db.connect(os.environ["SEMANTIC_MEMORY_DB"])
        codeindex.index_paths(cls.con, _TMP,
                              [os.path.join(_TMP, "src", name)
                               for name in ("a_b.py", "axb.py", "variants.py")],
                              force=True)

    @classmethod
    def tearDownClass(cls):
        cls.con.close()
        os.chdir(cls._cwd)

    def setUp(self):
        os.chdir(_TMP)

    def tearDown(self):
        os.chdir(_TMP)

    def test_pattern_helpers_escape_wildcards(self):
        self.assertEqual("%a\\_b%", search.like_contains("a_b")[0])
        self.assertEqual("%a\\%b%", search.like_contains("a%b")[0])
        self.assertEqual("a\\_b%", search.like_prefix("a_b")[0])
        # an escape character in the value is escaped too, so it stays literal
        self.assertEqual("%a\\\\b%", search.like_contains("a\\b")[0])

    def test_path_filter_does_not_treat_underscore_as_wildcard(self):
        hits = search.search_symbols(self.con, "load_data", 5,
                                     path_filter="src/a_b.py", use_embed=False)
        self.assertTrue(hits)
        self.assertEqual({"src/a_b.py"}, {hit["file"] for hit in hits})

    def test_percent_and_backslash_in_a_filter_are_literal(self):
        self.assertEqual([], search.search_symbols(
            self.con, "load_data", 5, path_filter="a%b.py", use_embed=False))
        self.assertEqual([], search.search_symbols(
            self.con, "load_data", 5, path_filter="src\\a_b.py", use_embed=False))
        self.assertEqual([], search.file_map(self.con, path_filter="a%b.py"))
        self.assertEqual([], search.file_map(self.con, path_filter="src\\a_b"))

    def test_symbol_name_prefix_fallback_is_literal(self):
        quals = [hit["qual"] for hit in search.symbol_by_name(self.con, "a_b")]
        self.assertIn("a_b", quals)
        self.assertNotIn("axb", quals)

    def test_project_map_filter_is_literal(self):
        paths = [entry["path"] for entry in search.file_map(self.con, "src/a_b.py")]
        self.assertEqual(["src/a_b.py"], paths)

    def test_mcp_filters_are_literal(self):
        code = mcp_server.call_tool(self.con, "code_search",
                                    {"query": "load_data", "path": "src/a_b.py"})
        self.assertIn("src/a_b.py", code)
        self.assertNotIn("src/axb.py", code)
        mapped = mcp_server.call_tool(self.con, "project_map", {"path": "src/a_b.py"})
        self.assertIn("src/a_b.py", mapped)
        self.assertNotIn("src/axb.py", mapped)

    def test_meta_key_patterns_accept_wildcard_names(self):
        """The `topic:` pattern is a literal constant, so topic names with
        wildcards are still stored and read back as plain keys."""
        db.meta_set(self.con, "topic:a%b", "7")
        db.meta_set(self.con, "topic:a_b", "8")
        topics = facts.known_topics(self.con)
        self.assertIn("a%b", topics)
        self.assertIn("a_b", topics)


if __name__ == "__main__":
    unittest.main()
