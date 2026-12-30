r"""P8: markdown section index — one ATX heading = one section symbol.

Covers the acceptance criteria of PLAN.md P8: heading extents and fences
(parser), the per-extension size cap, memory/ staying out, and the search
surface (exact-token FTS, the vector branch for scattered prose, outline/
project_map listing sections, no call graph).
"""

import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

import embedstub  # noqa: E402

embedstub.install()

from semantic_memory import codeindex, codeparse, config, db, mcp_server, search  # noqa: E402

DOC = """# Registry

Intro line, not a section body yet.

## П192 — решение про индексы

Тело секции про п192: почему так решили.

### Подраздел

Ещё текст внутри вложенной секции.

## другой раздел

```text
# это не заголовок
### и этот тоже
```

~~~
## и этот не заголовок
~~~

хвост документа.
"""

SCATTER = """# alpha section

почему

## beta section

демон

## gamma section

стартует

## delta section

медленно
"""


def write(root, rel, text):
    path = os.path.join(root, rel)
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8", newline="") as f:
        f.write(text)
    return path


class MarkdownParserTest(unittest.TestCase):
    def parse(self, text):
        return codeparse.parse("docs/x.md", text)

    def test_headings_become_sections_with_nested_extents(self):
        fp = self.parse(DOC)
        self.assertEqual("markdown", fp.lang)
        by_name = {s.name: s for s in fp.symbols}
        self.assertEqual({"Registry", "П192 — решение про индексы", "Подраздел",
                          "другой раздел"}, set(by_name))
        # a deeper heading belongs to its parent: "П192" ends before "другой
        # раздел" (same level), swallowing "Подраздел" entirely
        self.assertEqual("Registry", fp.symbols[0].name)
        self.assertEqual(1, fp.symbols[0].start)
        # an H1 is closed only by another H1 (or EOF): ## headings belong to it
        self.assertEqual(24, fp.symbols[0].end)
        p192 = by_name["П192 — решение про индексы"]
        self.assertEqual(5, p192.start)
        self.assertEqual(12, p192.end)  # ## другой раздел closes it
        sub = by_name["Подраздел"]
        self.assertEqual(9, sub.start)
        self.assertEqual(12, sub.end)  # same closer: the parent's extent end

    def test_eof_extent(self):
        fp = self.parse("# A\n\ntext\n\n## B\n\nlast\n")
        by_name = {s.name: s for s in fp.symbols}
        self.assertEqual(7, by_name["B"].end)  # last line: EOF extent

    def test_fenced_headings_are_content(self):
        fp = self.parse(DOC)
        names = {s.name for s in fp.symbols}
        self.assertNotIn("это не заголовок", names)
        self.assertNotIn("и этот тоже", names)
        self.assertNotIn("и этот не заголовок", names)
        self.assertIn("другой раздел", names)

    def test_fence_rules(self):
        # a closing fence repeats the character and is at least as long;
        # a longer run closes, a shorter one stays inside the fence
        text = ("# D\n\n````\nshorter `` inside\n````\n\n"
                "```\n# nope\n```\n\n## after\n\ntail\n")
        fp = self.parse(text)
        self.assertEqual({"D", "after"}, {s.name for s in fp.symbols})

    def test_decoration_stripped_from_name(self):
        fp = self.parse("# **Bold** и `code` и [link](http://x) кончается\n")
        self.assertEqual("Bold и code и link кончается", fp.symbols[0].name)
        self.assertEqual(fp.symbols[0].name, fp.symbols[0].qual)
        self.assertEqual("# **Bold** и `code` и [link](http://x) кончается",
                         fp.symbols[0].sig)

    def test_snake_case_underscores_survive(self):
        fp = self.parse("# про snake_case имена\n")
        self.assertEqual("про snake_case имена", fp.symbols[0].name)

    def test_not_headings(self):
        text = ("Title\n===\n\n---\n\n#nospace\n\n# \n\n#ok?\n\n## real\n\ntail\n")
        fp = self.parse(text)
        # setext underline, thematic break, `#nospace`, empty heading: none is
        # a heading; `#ok?` has no space after # — also not a heading
        self.assertEqual(["real"], [s.name for s in fp.symbols])

    def test_empty_section_is_the_heading_line(self):
        fp = self.parse("## A\n## B\ntext\n")
        by_name = {s.name: s for s in fp.symbols}
        self.assertEqual(1, by_name["A"].start)
        self.assertEqual(1, by_name["A"].end)  # immediately closed by ## B
        self.assertIn("## A", by_name["A"].body)

    def test_body_cap(self):
        text = "# A\n\n" + "x" * 500 + "\n"
        with mock.patch.object(config, "MAX_BODY_CHARS", 40):
            fp = self.parse(text)
        self.assertLessEqual(len(fp.symbols[0].body), 40)

    def test_crlf(self):
        fp = self.parse("## A\r\n\r\ntext\r\n\r\n## B\r\n\r\ntail\r\n")
        by_name = {s.name: s for s in fp.symbols}
        self.assertEqual({"A", "B"}, set(by_name))
        self.assertEqual(1, by_name["A"].start)
        self.assertEqual(4, by_name["A"].end)

    def test_no_calls_refs_imports(self):
        fp = self.parse(DOC)
        self.assertEqual([], fp.calls)
        self.assertEqual([], fp.refs)
        self.assertEqual([], fp.imports)  # "use "/"from " prose is not imports

    def test_kind_is_section(self):
        fp = self.parse(DOC)
        self.assertTrue(all(s.kind == "section" for s in fp.symbols))


class EligibilityTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="sm-mdcap-")

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _big(self, name, size, head):
        path = os.path.join(self.tmp, name)
        with open(path, "w", encoding="utf-8") as f:
            f.write(head + "padding\n" * (size // 8))
        self.assertGreater(os.path.getsize(path), config.MAX_FILE_BYTES)
        return path

    def test_md_over_the_code_cap_is_eligible_py_stays_capped(self):
        md = self._big("registry.md", 300_000, "# Registry\n")
        py = self._big("junk.py", 300_000, "def f():\n")
        self.assertTrue(codeindex._eligible_file(md))
        self.assertFalse(codeindex._eligible_file(py))

    def test_default_md_cap(self):
        self.assertEqual(2_000_000, config.MD_MAX_FILE_BYTES)
        self.assertEqual(config.MD_MAX_FILE_BYTES,
                         config.size_limit(".md"))
        self.assertEqual(config.MAX_FILE_BYTES, config.size_limit(".py"))

    def test_env_override(self):
        code = ("import sys; sys.path.insert(0, %r); "
                "from semantic_memory import config; "
                "print(config.MD_MAX_FILE_BYTES)" % ROOT)
        env = dict(os.environ, SEMANTIC_MEMORY_MD_MAX_FILE_BYTES="1234")
        out = subprocess.run([sys.executable, "-X", "utf8", "-c", code],
                             capture_output=True, text=True, env=env,
                             encoding="utf-8")
        self.assertEqual("1234", out.stdout.strip())


class MarkdownSearchTest(unittest.TestCase):
    """Index-level surface: sections flow through the normal machinery."""

    @classmethod
    def setUpClass(cls):
        cls._cwd = os.getcwd()
        cls._memory = config.MEMORY_DIR
        cls.tmp = tempfile.mkdtemp(prefix="sm-mdsearch-")
        write(cls.tmp, "docs/guide.md", DOC)
        write(cls.tmp, "docs/scatter.md", SCATTER)
        write(cls.tmp, "memory/notes.md", "# private\n\nshould stay out\n")
        write(cls.tmp, "src/app.py",
              "def handler(items):\n    return list(items)\n")
        os.chdir(cls.tmp)
        config.MEMORY_DIR = os.path.join(cls.tmp, "memory")
        cls.con = db.connect(os.path.join(cls.tmp, "index.db"))
        codeindex.index_root(cls.con, cls.tmp)
        cls.vec_calls = []
        cls._real_vec = search._vec

        def counting_vec(*args, **kwargs):
            cls.vec_calls.append(args)
            return []  # the vector branch contributes nothing

        search._vec = counting_vec

    @classmethod
    def tearDownClass(cls):
        search._vec = cls._real_vec
        config.MEMORY_DIR = cls._memory
        cls.con.close()
        os.chdir(cls._cwd)
        shutil.rmtree(cls.tmp, ignore_errors=True)

    def setUp(self):
        self.vec_calls.clear()

    def test_sections_are_indexed_and_memory_stays_out(self):
        rows = self.con.execute(
            "SELECT path, lang FROM file ORDER BY path").fetchall()
        self.assertEqual([("docs/guide.md", "markdown"),
                          ("docs/scatter.md", "markdown"),
                          ("src/app.py", "python")], rows)
        kinds = {r[0] for r in self.con.execute(
            "SELECT DISTINCT kind FROM sym WHERE file LIKE 'docs/%'")}
        self.assertEqual({"section"}, kinds)

    def test_exact_token_hits_a_section(self):
        hits = search.search_symbols(self.con, "П192", k=3)
        self.assertTrue(hits)
        self.assertEqual("docs/guide.md", hits[0]["file"])
        self.assertEqual("fts", hits[0]["via"])
        self.assertEqual("section", hits[0]["kind"])

    def test_scattered_prose_reaches_the_vector_branch(self):
        # four sections, each carrying exactly one query word: coverage never
        # reaches the floor, so the vector branch must run (ProseFillTest rule)
        search.search_symbols(self.con, "почему демон стартует медленно", k=4)
        self.assertEqual(1, len(self.vec_calls))

    def test_outline_and_map_list_sections(self):
        text = mcp_server.call_tool(
            self.con, "file_outline", {"path": "docs/guide.md"})
        self.assertIn("Registry", text)
        self.assertIn("П192", text)
        import json
        data = json.loads(mcp_server.call_tool(
            self.con, "file_outline", {"path": "docs/guide.md",
                                       "format": "json"}))
        self.assertEqual("section", data["symbols"][0]["kind"])
        map_text = mcp_server.call_tool(self.con, "project_map", {})
        self.assertIn("docs/guide.md", map_text)

    def test_code_search_compact_shows_section_kind(self):
        text = mcp_server.call_tool(
            self.con, "code_search", {"query": "П192", "k": 3, "compact": True})
        self.assertIn("[section]", text)

    def test_no_call_graph_for_sections(self):
        # markdown has no calls: callers on a section name finds nothing, and
        # the call table only carries rows from the code file
        self.assertEqual([], search.callers(self.con, "Registry"))
        files = {r[0] for r in self.con.execute(
            "SELECT DISTINCT file FROM call")}
        self.assertEqual({"src/app.py"}, files)


if __name__ == "__main__":
    unittest.main()
