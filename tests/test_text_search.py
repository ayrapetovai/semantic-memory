r"""text_search: live literal/regex search with caps, gitignore and hidden rules."""

import json
import os
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import embedstub  # noqa: E402

embedstub.install()

from semantic_memory import db, mcp_server, textsearch  # noqa: E402

APP = '''"""App module."""
import re

MIN_VECTOR_SIM = 0.45


def _reset_schema(con):
    """Drop and recreate the tables."""
    con.execute("DROP TABLE IF EXISTS sym")
'''

FILES = {
    ".gitignore": "build/\n*.tmp\n!keep.tmp\n",
    "src/app.py": APP,
    "README.md": "# Notes\nSet MIN_VECTOR_SIM=0.45 to tune recall.\n",
    "config.yaml": "search:\n  min_sim: 0.45\n  debug: true\n",
    "pyproject.toml": "[tool.ruff]\nline-length = 100\n",
    "tiny.txt": "TINY_NEEDLE_XYZ\n",
    "keep.tmp": "KEEP_ME_NEEDLE\n",
    ".github/workflows/ci.yml": "name: ci\non: [push]\n",
    ".env": "SECRET_TOKEN=abc123\n",
    "build/generated.js": "var MIN_VECTOR_SIM = 1;\n",
    "notes.tmp": "MIN_VECTOR_SIM here\n",
}


class TextSearchTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.mkdtemp()
        cls.root = os.path.join(cls.tmp, "project")
        for rel, text in FILES.items():
            full = os.path.join(cls.root, rel)
            os.makedirs(os.path.dirname(full), exist_ok=True)
            with open(full, "w", encoding="utf-8") as f:
                f.write(text)
        with open(os.path.join(cls.root, "bin.dat"), "wb") as f:
            f.write(b"HEADER\x00REST MIN_VECTOR_SIM")
        cls.cwd = os.getcwd()
        os.chdir(cls.root)
        cls.con = db.connect(os.path.join(cls.tmp, "index.db"))

    @classmethod
    def tearDownClass(cls):
        os.chdir(cls.cwd)
        cls.con.close()

    def call(self, args):
        return mcp_server.call_tool(self.con, "text_search", args)

    def call_json(self, args):
        return json.loads(self.call(dict(args, format="json")))

    def test_schema(self):
        tools = {t["name"]: t for t in mcp_server.TOOLS}
        self.assertIn("text_search", tools)
        props = set(tools["text_search"]["inputSchema"]["properties"])
        self.assertEqual({"pattern", "literal", "regex", "path", "glob",
                          "contextLines", "maxMatches", "maxBytes",
                          "includeHidden", "caseSensitive", "format"}, props)
        self.assertEqual(["pattern"], tools["text_search"]["inputSchema"]["required"])

    def test_literal_finds_config_key(self):
        data = self.call_json({"pattern": "MIN_VECTOR_SIM"})
        found = {m["file"] for m in data["matches"]}
        self.assertIn("src/app.py", found)
        self.assertIn("README.md", found)
        self.assertEqual(data["count"], len(data["matches"]))
        self.assertRegex(self.call({"pattern": "MIN_VECTOR_SIM"}),
                         r"\d+ matches in \d+ files")

    def test_literal_is_the_default(self):
        text = self.call({"pattern": r"def\s+_reset_schema"})
        self.assertIn("No matches", text)
        text = self.call({"pattern": r"def\s+_reset_schema", "regex": True})
        self.assertRegex(text, r"src/app\.py:\d+: def _reset_schema\(con\):")

    def test_regex_match_and_error(self):
        data = self.call_json({"pattern": r"def\s+_reset", "regex": True})
        self.assertEqual("regex", data["mode"])
        self.assertEqual(1, data["count"])
        text = self.call({"pattern": "def (", "regex": True})
        self.assertIn("invalid regex", text)

    def test_context_lines(self):
        text = self.call({"pattern": "DROP TABLE", "contextLines": 1})
        # the line before the match is the docstring, rendered as context (`NN-`)
        self.assertRegex(text, r"src/app\.py:\d+- .*Drop and recreate")
        self.assertRegex(text, r"src/app\.py:\d+: .*DROP TABLE")
        data = self.call_json({"pattern": "DROP TABLE", "contextLines": 2})
        match = data["matches"][0]
        # the match is the fixture's last line: context before only
        self.assertEqual(2, len(match["before"]))
        self.assertEqual([], match["after"])
        self.assertEqual({"n", "text"}, set(match["before"][0]))

    def test_non_indexed_files_are_searchable(self):
        self.assertIn("pyproject.toml:", self.call({"pattern": "line-length"}))
        self.assertIn("config.yaml:", self.call({"pattern": "min_sim"}))
        self.assertIn("README.md:", self.call({"pattern": "tune recall"}))

    def test_hidden_files_need_opt_in(self):
        self.assertIn("No matches", self.call({"pattern": "SECRET_TOKEN"}))
        text = self.call({"pattern": "SECRET_TOKEN", "includeHidden": True})
        self.assertIn(".env:1:", text)
        text = self.call({"pattern": "name: ci", "includeHidden": True})
        self.assertIn(".github/workflows/ci.yml:", text)

    def test_gitignore_is_respected(self):
        # build/generated.js and notes.tmp hold MIN_VECTOR_SIM but are ignored
        data = self.call_json({"pattern": "MIN_VECTOR_SIM"})
        found = {m["file"] for m in data["matches"]}
        self.assertNotIn("build/generated.js", found)
        self.assertNotIn("notes.tmp", found)
        # a negation re-includes keep.tmp after *.tmp
        self.assertIn("keep.tmp:", self.call({"pattern": "KEEP_ME_NEEDLE"}))

    def test_path_scope_and_escape(self):
        data = self.call_json({"pattern": "MIN_VECTOR_SIM", "path": "src"})
        self.assertEqual(["src/app.py"], [m["file"] for m in data["matches"]])
        self.assertIn("escapes the project root", self.call(
            {"pattern": "x", "path": "../outside"}))
        # an explicit path searches a file the ignore rules would otherwise skip
        self.assertIn("notes.tmp:", self.call(
            {"pattern": "MIN_VECTOR_SIM", "path": "notes.tmp"}))

    def test_module_rejects_escape_directly(self):
        with self.assertRaises(textsearch.TextSearchError):
            textsearch.search(self.root, "x", path="../outside")

    def test_glob_filters(self):
        data = self.call_json({"pattern": "MIN_VECTOR_SIM", "glob": "src/*.py"})
        self.assertEqual(["src/app.py"], [m["file"] for m in data["matches"]])
        text = self.call({"pattern": "name: ci", "glob": "*.yml",
                          "includeHidden": True})
        self.assertIn(".github/workflows/ci.yml:", text)
        data = self.call_json({"pattern": "min_sim", "glob": "*.yaml"})
        self.assertEqual(["config.yaml"], [m["file"] for m in data["matches"]])

    def test_max_matches_caps_and_reports_truncation(self):
        data = self.call_json({"pattern": "MIN_VECTOR_SIM", "maxMatches": 1})
        self.assertEqual(1, data["count"])
        self.assertTrue(data["truncated"])
        self.assertIn("[truncated: maxMatches cap]",
                      self.call({"pattern": "MIN_VECTOR_SIM", "maxMatches": 1}))

    def test_max_bytes_skips_large_files(self):
        # tiny.txt is 18 bytes; config.yaml is larger
        self.assertIn("tiny.txt:", self.call(
            {"pattern": "TINY_NEEDLE_XYZ", "maxBytes": 20}))
        self.assertIn("No matches", self.call(
            {"pattern": "min_sim", "maxBytes": 20}))

    def test_binary_files_are_skipped(self):
        data = self.call_json({"pattern": "MIN_VECTOR_SIM"})
        self.assertNotIn("bin.dat", {m["file"] for m in data["matches"]})

    def test_case_sensitivity(self):
        self.assertGreater(self.call_json({"pattern": "min_vector_sim"})["count"], 0)
        self.assertIn("No matches", self.call(
            {"pattern": "min_vector_sim", "caseSensitive": True}))

    def test_argument_errors(self):
        self.assertIn("'pattern' is required", self.call({"glob": "*.py"}))
        self.assertIn("not both", self.call(
            {"pattern": "x", "literal": True, "regex": True}))
        self.assertIn("integers", self.call(
            {"pattern": "x", "contextLines": "many"}))

    def test_json_shape(self):
        data = self.call_json({"pattern": "MIN_VECTOR_SIM", "contextLines": 1})
        self.assertEqual("literal", data["mode"])
        self.assertEqual({"pattern", "mode", "matches", "count", "files",
                          "truncated", "stopReason"}, set(data))
        match = data["matches"][0]
        self.assertEqual({"file", "line", "text", "before", "after"}, set(match))
        self.assertIsInstance(match["line"], int)

    def test_works_without_an_index(self):
        # text_search never touches the database: a fresh root with no index
        # still answers, which is the point of searching live files.
        fresh = os.path.join(self.tmp, "fresh")
        os.makedirs(fresh)
        with open(os.path.join(fresh, "only.txt"), "w", encoding="utf-8") as f:
            f.write("LIVE FILE NEEDLE\n")
        cwd = os.getcwd()
        os.chdir(fresh)
        try:
            self.assertIn("only.txt:1:", mcp_server.call_tool(
                self.con, "text_search", {"pattern": "LIVE FILE NEEDLE"}))
        finally:
            os.chdir(cwd)


if __name__ == "__main__":
    unittest.main()