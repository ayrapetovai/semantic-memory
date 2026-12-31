r"""The preamble (module) symbol and the honest outline of symbol-less files.

BUG fix 2026-12-31 (PLAN.md "BUG" section, option a): every file gains one
synthesized kind="module" symbol spanning its preamble — the docstring,
header comments, imports and __all__ a per-symbol index never saw. Facades
and constants-only modules become searchable through code_search, and
outline/file_outline report an indexed symbol-less file honestly instead of
"not indexed".
"""

import contextlib
import io
import os
import shutil
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

# P12: deterministic fake vectors — no model load anywhere in the suite.
import embedstub  # noqa: E402

embedstub.install()

from semantic_memory import cli, codeindex, config, db, mcp_server, search  # noqa: E402

FACADE = '''"""Re-export facade for the widget ops.

Distinctive marker phrase: zephyr facade lattice.
"""
from .widget_ops import Widget, load_widget

__all__ = ["Widget", "load_widget"]
'''

WITH_SYMBOLS = '''"""Module docstring with the marker phrase: quasar preamble band.

Later prose that belongs to no symbol.
"""
from . import widget_ops


def build_thing(a, b):
    """Build a thing."""
    return a + b
'''


class PreambleSymbolTest(unittest.TestCase):
    def setUp(self):
        self._cwd = os.getcwd()
        self.tmp = tempfile.mkdtemp(prefix="sm-preamble-")
        self._db = config.DB
        config.DB = os.path.join(self.tmp, "index.db")
        os.chdir(self.tmp)
        self.con = db.connect(config.DB)

    def tearDown(self):
        config.DB = self._db
        os.chdir(self._cwd)
        self.con.close()
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _write(self, name, text):
        path = os.path.join(self.tmp, name)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w", encoding="utf-8") as f:
            f.write(text)
        return path

    def _index(self):
        codeindex.index_root(self.con, self.tmp)

    def _syms(self, rp):
        return self.con.execute(
            "SELECT name, qual, kind, start, end, sig, body FROM sym "
            "WHERE file = ? ORDER BY start", (rp,)).fetchall()

    def test_facade_gets_a_searchable_preamble(self):
        self._write("facade.py", FACADE)
        self._index()
        rows = self._syms("facade.py")
        self.assertEqual(len(rows), 1)  # the file has no definitions at all
        name, qual, kind, start, end, sig, body = rows[0]
        self.assertEqual((name, qual, kind), ("facade.py", "facade.py", "module"))
        self.assertEqual(start, 1)
        self.assertEqual(end, len(FACADE.splitlines()))  # no symbols: whole file
        self.assertIn("zephyr facade lattice", body)
        hits = search.search_symbols(self.con, "zephyr facade lattice", k=5)
        self.assertIn("facade.py", [h["file"] for h in hits])

    def test_file_with_symbols_gets_the_preamble_above_the_first_def(self):
        self._write("thing.py", WITH_SYMBOLS)
        self._index()
        rows = self._syms("thing.py")
        self.assertEqual([r[2] for r in rows], ["module", "function"])
        self.assertEqual(rows[0][3], 1)           # preamble starts at line 1
        self.assertLess(rows[0][4], rows[1][3])   # ends before the def starts
        hits = search.search_symbols(self.con, "quasar preamble band", k=5)
        self.assertIn("thing.py", [h["file"] for h in hits])

    def test_def_first_file_gets_no_pseudo_symbol(self):
        self._write("direct.py", "def only():\n    return 1\n")
        self._index()
        self.assertEqual([r[2] for r in self._syms("direct.py")], ["function"])

    def test_empty_file_stays_symbol_less_and_the_outline_says_so(self):
        self._write("empty.py", "")
        self._index()
        self.assertIsNotNone(self.con.execute(
            "SELECT lines FROM file WHERE path = 'empty.py'").fetchone())
        outline = mcp_server.call_tool(self.con, "file_outline",
                                       {"path": "empty.py"})
        self.assertIn("indexed but has no symbols", outline)
        self.assertNotIn("not indexed", outline)

    def test_markdown_is_left_to_its_sections(self):
        self._write("guide.md", "Intro before any heading.\n\n# Section\n\nBody.\n")
        self._index()
        kinds = [r[2] for r in self._syms("guide.md")]
        self.assertNotIn("module", kinds)
        self.assertIn("section", kinds)

    def test_not_indexed_paths_get_the_reason(self):
        self._write("notes.xyz", "hello")
        self._index()
        self._write("later.py", "def g():\n    pass\n")  # written after the run
        out = mcp_server.call_tool(self.con, "file_outline",
                                   {"path": "notes.xyz"})
        self.assertIn("not indexed", out)
        self.assertIn("extension", out)
        out2 = mcp_server.call_tool(self.con, "file_outline",
                                    {"path": "later.py"})
        self.assertIn("new since the last index", out2)

    def test_cli_outline_tells_the_truth(self):
        self._write("facade.py", FACADE)
        self._write("empty.py", "")
        self._index()
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            rc = cli.main(["outline", "facade.py", "--root", self.tmp])
        self.assertEqual(0, rc)
        self.assertIn("[module]", buf.getvalue())
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            rc = cli.main(["outline", "empty.py", "--root", self.tmp])
        self.assertEqual(0, rc)
        self.assertIn("file indexed, no symbols", buf.getvalue())
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            rc = cli.main(["outline", "ghost.py", "--root", self.tmp])
        self.assertEqual(1, rc)
        self.assertIn("file not found", buf.getvalue())


if __name__ == "__main__":
    unittest.main()