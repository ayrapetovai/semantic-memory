r"""Phase 3: compact symbol/code output and the batch tool."""

import os
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

_TMP = tempfile.mkdtemp()
os.environ["SEMANTIC_MEMORY_DB"] = os.path.join(_TMP, "index.db")

import embedstub  # noqa: E402

embedstub.install()

from semantic_memory import codeindex, config, db, mcp_server, search  # noqa: E402

RENDER = '''"""Rendering helpers."""

def render_one():
    """First renderer."""
    a = 1
    b = 2
    c = 3
    d = 4
    e = 5
    return a + b + c + d + e


def render_two():
    """Second renderer."""
    f = 6
    g = 7
    return f + g
'''

LOADER = '''"""Loader."""


def load_data(path):
    """Read rows."""
    return open(path, encoding="utf-8").read()
'''


class TokenEfficiencyTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        # re-set at run time, not just at import: discover imports every
        # module before running any, and a later module's import-time write
        # would otherwise point this class at another module's database
        os.environ["SEMANTIC_MEMORY_DB"] = os.path.join(_TMP, "index.db")
        os.makedirs(os.path.join(_TMP, "src"))
        for name, text in (("render.py", RENDER), ("a_b.py", LOADER),
                           ("axb.py", LOADER)):
            with open(os.path.join(_TMP, "src", name), "w", encoding="utf-8") as f:
                f.write(text)
        cls._cwd = os.getcwd()
        os.chdir(_TMP)
        cls.con = db.connect(os.environ["SEMANTIC_MEMORY_DB"])
        codeindex.index_paths(
            cls.con, _TMP,
            [os.path.join(_TMP, "src", name)
             for name in ("render.py", "a_b.py", "axb.py")], force=True)

    @classmethod
    def tearDownClass(cls):
        cls.con.close()
        os.chdir(cls._cwd)

    def setUp(self):
        os.chdir(_TMP)

    def call(self, name, args):
        return mcp_server.call_tool(self.con, name, args)

    def test_schema_exposes_new_arguments(self):
        tools = {tool["name"]: tool for tool in mcp_server.TOOLS}
        self.assertIn("batch", tools)
        symbol = tools["symbol"]["inputSchema"]["properties"]
        self.assertEqual({"name", "body", "maxLines", "lines", "path", "format"},
                         set(symbol))
        self.assertIn("compact", tools["code_search"]["inputSchema"]["properties"])

    def test_symbol_defaults_to_no_body(self):
        text = self.call("symbol", {"name": "render_one"})
        self.assertIn("render_one [function]", text)
        self.assertNotIn("    body:", text)
        self.assertNotIn("a = 1", text)

    def test_body_flag_and_full_alias(self):
        for value in (True, "full"):
            text = self.call("symbol", {"name": "render_one", "body": value})
            self.assertIn("    body:", text)
            self.assertIn("a = 1", text)
        self.assertNotIn("    body:", self.call(
            "symbol", {"name": "render_one", "body": False}))

    def test_max_lines_caps_the_body(self):
        text = self.call("symbol", {"name": "render_one", "body": True, "maxLines": 2})
        lines = [line for line in text.splitlines() if " | " in line]
        self.assertEqual(2, len(lines))

    def test_lines_select_absolute_range_and_clamp_to_symbol(self):
        sym = search.symbol_by_name(self.con, "render_one")[0]
        start, end = sym["start"], sym["end"]
        text = self.call("symbol", {"name": "render_one",
                                    "lines": [start + 2, start + 4]})
        self.assertIn("    lines %d-%d:" % (start + 2, start + 4), text)
        self.assertIn("    %4d |     a = 1" % (start + 2), text)
        self.assertIn("    %4d |     c = 3" % (start + 4), text)

        clamped = self.call("symbol", {"name": "render_one", "lines": [1, 10000]})
        self.assertIn("    lines %d-%d:" % (start, end), clamped)
        self.assertIn("    %4d | def render_one():" % start, clamped)

        capped = self.call("symbol", {"name": "render_one",
                                      "lines": [start, start + 5], "maxLines": 2})
        self.assertEqual(2, len([line for line in capped.splitlines() if " | " in line]))

    def test_stale_lines_come_from_snapshot_with_reindex_hint(self):
        path = os.path.join(_TMP, "src", "render.py")
        with open(path, encoding="utf-8") as f:
            original = f.read()
        sym = search.symbol_by_name(self.con, "render_one")[0]
        try:
            with open(path, "w", encoding="utf-8") as f:
                f.write(original.replace("return a + b + c + d + e", "return 999"))
            st = os.stat(path)
            stamp = st.st_mtime_ns + 1_000_000_000
            os.utime(path, ns=(stamp, stamp))
            text = self.call("symbol", {"name": "render_one",
                                        "lines": [sym["start"] + 6, sym["start"] + 7]})
            self.assertIn("[snapshot]", text)
            self.assertIn("index_rebuild(path='src/render.py')", text)
            self.assertIn("return a + b + c + d + e", text)
            self.assertNotIn("return 999", text)
        finally:
            with open(path, "w", encoding="utf-8") as f:
                f.write(original)
            codeindex.index_paths(self.con, _TMP, [path], force=True)

    def test_symbol_path_filter_is_literal(self):
        for name in ("a_b.py", "axb.py"):
            other = "axb.py" if name == "a_b.py" else "a_b.py"
            text = self.call("symbol", {"name": "load_data", "path": "src/" + name})
            self.assertIn("src/" + name, text)
            self.assertNotIn("src/" + other, text)

    def test_body_budget_is_shared_across_matches(self):
        self.assertEqual(2, len(search.symbol_by_name(self.con, "render")))
        original = config.SYMBOL_RESULT_MAX_LINES
        config.SYMBOL_RESULT_MAX_LINES = 3
        try:
            text = self.call("symbol", {"name": "render", "body": True})
        finally:
            config.SYMBOL_RESULT_MAX_LINES = original
        lines = [line for line in text.splitlines() if " | " in line]
        self.assertEqual(3, len(lines))
        self.assertIn("budget exhausted", text)

    def test_code_search_compact_is_one_line_per_hit(self):
        plain = self.call("code_search", {"query": "render_one", "k": 1,
                                          "useEmbed": False})
        compact = self.call("code_search", {"query": "render_one", "k": 1,
                                            "useEmbed": False, "compact": True})
        self.assertIn("doc:", plain)
        self.assertNotIn("doc:", compact)
        self.assertIn("via=", compact)
        self.assertEqual(2, len(compact.splitlines()))

    def test_batch_isolates_errors_and_dedupes(self):
        text = self.call("batch", {"calls": [
            {"name": "symbol", "arguments": {"name": "render_one"}},
            {"name": "symbol", "arguments": {"name": "render_one"}},
            {"name": "missing", "arguments": {}},
        ]})
        self.assertIn("batch (2 result(s))", text)
        self.assertIn("1 duplicate call(s) omitted", text)
        self.assertIn("error: ValueError: unknown tool", text)

    def test_batch_limits(self):
        nested = self.call("batch", {"calls": [
            {"name": "batch", "arguments": {"calls": []}}]})
        self.assertIn("batch cannot be nested", nested)
        many = self.call("batch", {"calls": [
            {"name": "symbol", "arguments": {"name": "render_one"}} for _ in range(9)]})
        self.assertIn("at most 8 subcalls", many)
        small = self.call("batch", {"calls": [
            {"name": "symbol", "arguments": {"name": "render_one", "body": True}}],
            "maxResultChars": 40})
        self.assertLessEqual(len(small), 40)
        self.assertIn("truncated", small)

    def test_batch_validates_subcall_paths(self):
        text = self.call("batch", {"calls": [
            {"name": "symbol", "arguments": {"name": "render_one", "path": ".."}}]})
        self.assertIn("path escapes the project root", text)


if __name__ == "__main__":
    unittest.main()
