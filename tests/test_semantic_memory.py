r"""Smoke tests for semantic-memory: code parsing, index, search, MCP tools.

Run: python tests/test_semantic_memory.py   (from the semantic-memory folder)
"""

import json
import os
import shutil
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

# P12: deterministic fake vectors — no model load anywhere in the suite.
import embedstub  # noqa: E402

embedstub.install()

_TMP = tempfile.mkdtemp()
os.environ["SEMANTIC_MEMORY_DB"] = os.path.join(_TMP, "index.db")

from semantic_memory import bridge, codeindex, codeparse, config, db, embed, facts, mcp_server, search  # noqa: E402

SERVICE = '''"""Line search server."""
import json


def build_index(rows):
    """Build a line index keyed by id."""
    return {r["id"]: r for r in rows}


class Store:
    """Document storage."""

    def load(self, path):
        """Read a document from a file."""
        with open(path, encoding="utf-8") as f:
            return json.loads(f.read())


def search(store, query):
    idx = build_index(store.load("docs.json"))
    return [v for v in idx.values() if query in v["text"]]
'''

JS = '''export class Panel {
  constructor(opts) {
    this.opts = opts;
  }

  render(items) {
    return items.map(i => this.row(i));
  }

  row(item) {
    return `<div>${item.name}</div>`;
  }
}
'''

# Ten near-identical handlers sharing query tokens: one query has >= k exact
# token hits, which is the condition the adaptive vector branch keys on (P1.4).
LOTS = "\n\n\n".join(
    'def widget_%s(rows):\n'
    '    """Widget handler: build rows for the cache."""\n'
    '    return [r for r in rows if r]\n' % name
    for name in ("alpha", "beta", "gamma", "delta", "epsilon",
                 "zeta", "eta", "theta", "iota", "kappa"))

# Ten handlers whose docstrings each share exactly one common Russian word
# with a prose query — the scattered weak-match shape (n=4 content tokens,
# coverage floor 2) that must not count toward the fill, so the vector
# branch runs.
PROSE = "\n\n\n".join(
    'def handler_%s(items):\n'
    '    """Обработчик очереди: %s."""\n'
    '    return list(items)\n' % (name, word)
    for name, word in zip(
        ("one", "two", "three", "four", "five", "six",
         "seven", "eight", "nine", "ten"),
        ("защита", "дублирования", "сообщения", "защита", "дублирования",
         "сообщения", "защита", "дублирования", "сообщения", "защита")))

# Ten guards whose docstrings carry the full query phrase literally: the
# coverage floor is met by every candidate, so the fast path is kept.
LITERAL = "\n\n\n".join(
    'def guard_%s(items):\n'
    '    """Защита от дублирования сообщений в очереди."""\n'
    '    return list(items)\n' % name
    for name in ("one", "two", "three", "four", "five",
                 "six", "seven", "eight", "nine", "ten"))


class SemanticMemoryTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls._cwd = os.getcwd()
        os.chdir(_TMP)  # the code root for MCP and CLI is the process cwd
        os.makedirs(os.path.join(_TMP, "src"), exist_ok=True)
        with open(os.path.join(_TMP, "src", "service.py"), "w", encoding="utf-8") as f:
            f.write(SERVICE)
        with open(os.path.join(_TMP, "src", "panel.js"), "w", encoding="utf-8") as f:
            f.write(JS)
        config.MEMORY_DIR = os.path.join(_TMP, "memory")
        cls.con = db.connect()
        files, symbols, changed, removed = codeindex.index_root(cls.con, _TMP)
        cls.files = files
        cls.symbols = symbols

    @classmethod
    def tearDownClass(cls):
        cls.con.close()
        os.chdir(cls._cwd)

    def test_index_counts(self):
        self.assertEqual(self.files, 2)
        self.assertGreaterEqual(self.symbols, 6)

    def test_python_symbols(self):
        names = {s["qual"] for s in search.search_symbols(self.con, "build index", 5)}
        self.assertIn("build_index", names)
        outline = self.con.execute(
            "SELECT qual FROM sym WHERE file = 'src/service.py' ORDER BY start").fetchall()
        # The preamble module symbol leads the file (start = 1).
        self.assertEqual([r[0] for r in outline],
                         ["src/service.py", "build_index", "Store", "Store.load",
                          "search"])

    def test_js_symbols(self):
        rows = self.con.execute(
            "SELECT qual, kind FROM sym WHERE file = 'src/panel.js' ORDER BY start").fetchall()
        self.assertEqual([r[0] for r in rows], ["Panel", "Panel.constructor",
                                                "Panel.render", "Panel.row"])

    def test_embedding_offsets(self):
        """Vectors align by file start + position, so every symbol gets one — not only
        the symbols of the first files (the running counter double-counted them before)."""
        if not embed.available():
            self.skipTest("fastembed is not installed")
        total = self.con.execute("SELECT COUNT(*) FROM sym").fetchone()[0]
        self.assertEqual(total, self.con.execute("SELECT COUNT(*) FROM sym_vec").fetchone()[0])
        last = self.con.execute(
            "SELECT id FROM sym WHERE file = 'src/panel.js' ORDER BY start DESC LIMIT 1"
        ).fetchone()[0]
        self.assertIsNotNone(self.con.execute("SELECT emb FROM sym_vec WHERE id = ?", (last,)).fetchone())
        self.assertEqual([], codeindex.symbols_without_vectors(self.con))

    def test_missing_vectors_are_rebuilt(self):
        """A database indexed by the old offset heals on the next reindex: the files
        whose symbols have no vector are re-embedded, the rest is left alone."""
        if not embed.available():
            self.skipTest("fastembed is not installed")
        self.con.execute("DELETE FROM sym_vec WHERE id IN"
                         " (SELECT id FROM sym WHERE file = 'src/panel.js')")
        self.con.commit()
        self.assertEqual(["src/panel.js"], codeindex.symbols_without_vectors(self.con))
        codeindex.index_root(self.con, _TMP)
        self.assertEqual([], codeindex.symbols_without_vectors(self.con))

    def test_missing_vectors_heal_again(self):
        """The rebuild is not one-shot: a file whose symbols lost their vectors is
        re-embedded on the next index_root."""
        if not embed.available():
            self.skipTest("embeddings unavailable")
        self.con.execute(
            "DELETE FROM sym_vec WHERE id IN (SELECT id FROM sym WHERE file = 'src/service.py')")
        self.con.commit()
        self.assertEqual(["src/service.py"], codeindex.symbols_without_vectors(self.con))
        codeindex.index_root(self.con, _TMP)
        self.assertEqual([], codeindex.symbols_without_vectors(self.con))

    def test_vector_matrix_cached_across_queries(self):
        """The embedding matrix is unpacked once per index generation, not per query."""
        if not embed.available():
            self.skipTest("fastembed is not installed")
        search.clear_vector_cache()
        first = search.search_symbols(self.con, "store load json", 4)
        self.assertEqual(1, len(search._VEC_CACHE))
        second = search.search_symbols(self.con, "store load json", 4)
        self.assertEqual([h["qual"] for h in first], [h["qual"] for h in second])
        self.assertEqual(1, len(search._VEC_CACHE))

    def test_vector_cache_invalidated_by_vector_write(self):
        """Deleting a vector keeps ids and counts, so only the generation stamp makes the
        cached matrix answer with the new state."""
        if not embed.available():
            self.skipTest("fastembed is not installed")
        search.clear_vector_cache()
        rid = self.con.execute("SELECT id FROM sym WHERE qual = 'Store.load'").fetchone()[0]
        self.assertIn(rid, search._vec(self.con, "sym_vec", "store load json", 8))
        self.con.execute("DELETE FROM sym_vec WHERE id = ?", (rid,))
        db.bump_vecgen(self.con)
        self.con.commit()
        self.assertNotIn(rid, search._vec(self.con, "sym_vec", "store load json", 8))
        codeindex.index_paths(self.con, _TMP,
                              [os.path.join(_TMP, "src", "service.py")], force=True)
        self.assertEqual([], codeindex.symbols_without_vectors(self.con))

    def test_vector_cache_variants_are_bounded(self):
        """lang and path are separate matrices; the cache holds a few of them, no more."""
        if not embed.available():
            self.skipTest("fastembed is not installed")
        search.clear_vector_cache()
        for lang, path in ((None, None), ("python", None), (None, "src"),
                           ("javascript", None), (None, "src/panel.js"),
                           ("python", "src")):
            search.search_symbols(self.con, "build index", 4, lang=lang, path_filter=path)
        self.assertLessEqual(len(search._VEC_CACHE), config.VEC_CACHE_CAP)

    def test_short_embedding_batch_is_dropped(self):
        """A batch shorter than the symbols must not shift vectors onto neighbours."""
        if not embed.available():
            # Without fastembed no file in the shared tree has vectors at all,
            # so the "neighbours keep their vectors" premise does not hold.
            self.skipTest("fastembed is not installed")
        real = embed.embed
        embed.embed = lambda texts: [real(texts[0])] if texts else []
        try:
            files, symbols, _ = codeindex.index_paths(
                self.con, _TMP, [os.path.join(_TMP, "src", "service.py")], force=True)
        finally:
            embed.embed = real
        self.assertEqual(files, 1)
        # 4 parsed symbols + the preamble module symbol (the file has a
        # docstring and an import above its first def).
        self.assertEqual(5, symbols)
        rows = self.con.execute(
            "SELECT id FROM sym_vec WHERE id IN (SELECT id FROM sym WHERE file = 'src/service.py')"
        ).fetchall()
        self.assertEqual([], rows)
        # the symbols themselves survive, and the next index_root re-embeds them
        self.assertEqual(["src/service.py"], codeindex.symbols_without_vectors(self.con))
        if embed.available():
            codeindex.index_root(self.con, _TMP)
            self.assertEqual([], codeindex.symbols_without_vectors(self.con))

    def test_callers_and_refs(self):
        callers = search.callers(self.con, "build_index")
        self.assertEqual([c["qual"] for c in callers], ["search"])
        callees = {r["callee"]: r for r in search.callees(self.con, "search")}
        self.assertEqual(callees["build_index"]["file"], "src/service.py")
        self.assertEqual(callees["build_index"]["line"], 5)
        self.assertEqual(callees["build_index"]["kind"], "function")
        # `store.load(...)` names a method reached through a variable: it resolves
        # to Store.load, not to the line of the call.
        self.assertEqual(callees["load"]["line"], 13)
        self.assertEqual(callees["load"]["kind"], "function")
        # an external call has no definition in the index, so it keeps its call site
        self.assertEqual(callees["values"]["line"], 21)
        self.assertIsNone(callees["values"]["kind"])
        refs = search.references(self.con, "build_index")
        self.assertTrue(any(r["file"] == "src/service.py" for r in refs))

    def test_symbol_body(self):
        found = search.symbol_by_name(self.con, "Store.load")
        self.assertEqual(len(found), 1)
        body = search.symbol_body(self.con, found[0]["id"])
        self.assertIn("json.loads", body["body"])

    def test_incremental_reindex(self):
        files, symbols, changed = codeindex.index_paths(
            self.con, _TMP, codeindex.iter_code(_TMP))
        self.assertEqual(len(changed), 0)
        with open(os.path.join(_TMP, "src", "extra.py"), "w", encoding="utf-8") as f:
            f.write("def extra_helper():\n    return 1\n")
        files, symbols, changed = codeindex.index_paths(
            self.con, _TMP, codeindex.iter_code(_TMP))
        self.assertEqual(files, 1)
        self.assertIn("extra_helper", search.symbol_by_name(self.con, "extra_helper")[0]["qual"])

    def test_dot_directories_are_indexed_only_from_the_allow_list(self):
        """Plugin code under .opencode is indexed; other dot-directories stay out."""
        root = tempfile.mkdtemp()
        for rel in (".opencode/plugins/p/index.ts", ".hidden/secret.py",
                    ".git/hook.py", "src/main.py"):
            path = os.path.join(root, rel)
            os.makedirs(os.path.dirname(path), exist_ok=True)
            with open(path, "w", encoding="utf-8") as f:
                f.write("def f():\n    return 1\n")
        # Paths are compared with "/" because that is how the index stores them
        # (codeindex.rel normalizes separators); on Windows relpath gives "\\".
        names = {os.path.relpath(p, root).replace("\\", "/")
                 for p in codeindex.iter_code(root)}
        self.assertIn(".opencode/plugins/p/index.ts", names)
        self.assertIn("src/main.py", names)
        self.assertNotIn(".hidden/secret.py", names)
        self.assertNotIn(".git/hook.py", names)

    def test_facts(self):
        facts.append_fact(self.con, "Cooling fan: 120 mm, 45 dB, 35 W.", "hardware")
        facts.rebuild_facts(self.con)
        hits = search.search_facts(self.con, "cooling fan", 3, "hardware")
        self.assertTrue(hits)
        self.assertEqual(hits[0]["topic"], "hardware")

    def test_mcp_tools(self):
        text = mcp_server.call_tool(self.con, "code_search", {"query": "build index"})
        self.assertIn("build_index", text)
        outline = mcp_server.call_tool(self.con, "file_outline", {"path": "src/service.py"})
        self.assertIn("Store.load", outline)
        callees = mcp_server.call_tool(self.con, "callees", {"name": "search"})
        self.assertIn("Calls:", callees)
        self.assertIn("src/service.py:5  build_index [function]", callees)
        stats = mcp_server.call_tool(self.con, "index_stats", {})
        self.assertIn("files", stats)
        self.assertIn("symbols with a vector", stats)
        # 13 + batch, plus Phase 5 topics_list and facts_list, plus text_search,
        # plus P2.4 recall, plus P4.1 decisions_for, plus P4.3 review_brief,
        # plus P13 code_dupes.
        self.assertEqual(len(mcp_server.TOOLS), 21)
        self.assertEqual({"facts_list", "topics_list", "text_search"}
                         - {t["name"] for t in mcp_server.TOOLS}, set())

    def test_mcp_json_format(self):
        """format: json returns the same data the text view is rendered from."""
        stats = json.loads(mcp_server.call_tool(self.con, "index_stats",
                                                {"format": "json"}))
        self.assertTrue(stats["files"])
        self.assertIn("warnings", stats)
        self.assertTrue(os.path.isabs(stats["dbPath"]))
        self.assertGreater(stats["dbBytes"], 0)
        self.assertEqual(0, stats["staleFiles"])
        self.assertEqual(0, stats["missingFiles"])
        self.assertIsNone(stats["unindexedFiles"])
        self.assertIsNone(stats["unindexedPaths"])
        hits = json.loads(mcp_server.call_tool(self.con, "code_search",
                                               {"query": "build index", "format": "json"}))
        self.assertIn("build_index", hits["hits"][0]["qual"])
        miss = json.loads(mcp_server.call_tool(self.con, "symbol",
                                               {"name": "zzz", "format": "json"}))
        self.assertEqual(miss["symbols"], [])
        self.assertTrue(miss["message"])
        batch = json.loads(mcp_server.call_tool(self.con, "batch", {"calls": [
            {"name": "index_stats", "arguments": {}}, {"name": "batch", "arguments": {}}],
            "format": "json"}))
        self.assertEqual(len(batch["calls"]), 2)
        self.assertTrue(batch["calls"][0]["data"]["files"])
        self.assertEqual(batch["calls"][1]["error"], "batch cannot be nested")
        self.assertFalse(batch["truncated"])
        # Any other value renders the text the model reads by default.
        text = mcp_server.call_tool(self.con, "index_stats", {"format": "text"})
        self.assertIn("semantic-memory index", text)
        self.assertNotIn("freshness:", text)
        # The schema advertises format for read tools; write tools stay text-only.
        schemas = {t["name"]: t["inputSchema"]["properties"] for t in mcp_server.TOOLS}
        self.assertEqual(schemas["code_search"]["format"]["enum"], ["text", "json"])
        self.assertEqual("text", schemas["index_stats"]["format"]["default"])
        self.assertTrue(schemas["index_stats"]["freshness"]["default"])
        self.assertFalse(schemas["index_stats"]["deep"]["default"])
        self.assertNotIn("format", schemas["facts_add"])
        self.assertNotIn("format", schemas["index_rebuild"])

    def test_mcp_json_error_is_json(self):
        """A JSON client must not have to parse a bare error string as JSON."""
        with self.assertRaises(json.JSONDecodeError):
            json.loads(mcp_server.call_tool(
                self.con, "file_read", {"path": "../outside.py"}))
        error = json.loads(mcp_server.call_tool(
            self.con, "file_read", {"path": "../outside.py", "format": "json"}))
        self.assertIn("escapes the project root", error["error"])

    def test_mcp_code_search_without_vectors(self):
        """useEmbed=false searches exact tokens only, like --no-embed in the CLI."""
        hits = mcp_server.call_tool(self.con, "code_search",
                                    {"query": "build_index", "useEmbed": False})
        self.assertIn("build_index", hits)
        nonsense = mcp_server.call_tool(self.con, "code_search",
                                        {"query": "zzzqqqxxxyyy", "useEmbed": False})
        self.assertIn("exact tokens", nonsense)
        self.assertNotIn("relevance floor", nonsense)

    def test_mcp_code_search_preview(self):
        """previewLines adds numbered source lines under the top hits only."""
        base = mcp_server.call_tool(self.con, "code_search", {"query": "build index"})
        self.assertNotIn("preview", base)
        data = json.loads(mcp_server.call_tool(
            self.con, "code_search",
            {"query": "build index", "previewLines": 3, "previewTopN": 1,
             "format": "json"}))
        top = data["hits"][0]
        self.assertIn("build_index", top["qual"])
        prev = top["preview"]
        self.assertFalse(prev["snapshot"])
        self.assertIsNone(prev["note"])
        self.assertEqual(3, len(prev["lines"]))
        self.assertEqual(top["start"], prev["start"])
        self.assertEqual([top["start"] + i for i in range(3)],
                         [r["n"] for r in prev["lines"]])
        if len(data["hits"]) > 1:
            self.assertNotIn("preview", data["hits"][1])
        text = mcp_server.call_tool(
            self.con, "code_search",
            {"query": "build index", "previewLines": 3, "previewTopN": 1})
        self.assertRegex(text, r"preview \(lines 5-7\):\n\s+5 \| def build_index")
        # the rest of the answer is unchanged: every plain hit line still renders
        for line in base.splitlines()[1:]:
            self.assertIn(line, text)

    def test_mcp_code_search_preview_compact_suppresses(self):
        """compact wins over preview args: one line per hit, no preview data."""
        text = mcp_server.call_tool(self.con, "code_search",
                                    {"query": "build index", "previewLines": 3,
                                     "compact": True})
        self.assertNotIn("preview", text)
        data = json.loads(mcp_server.call_tool(
            self.con, "code_search",
            {"query": "build index", "previewLines": 3, "compact": True,
             "format": "json"}))
        self.assertNotIn("preview", data["hits"][0])

    def test_mcp_code_search_preview_stale_uses_snapshot(self):
        """A stale file previews the indexed snapshot, never current disk text."""
        path = os.path.join(_TMP, "src", "service.py")
        with open(path, encoding="utf-8") as f:
            original = f.read()
        try:
            with open(path, "w", encoding="utf-8") as f:
                f.write("def build_index(rows):\n    return {}\n")
            data = json.loads(mcp_server.call_tool(
                self.con, "code_search",
                {"query": "keyed by id", "useEmbed": False, "previewLines": 2,
                 "format": "json"}))
            hit = next(h for h in data["hits"] if h["qual"] == "build_index")
            prev = hit["preview"]
            self.assertTrue(prev["snapshot"])
            self.assertIn("snapshot", prev["note"])
            self.assertEqual(["def build_index(rows):",
                              '    """Build a line index keyed by id."""'],
                             [r["text"] for r in prev["lines"]])
            text = mcp_server.call_tool(
                self.con, "code_search",
                {"query": "keyed by id", "useEmbed": False, "previewLines": 2})
            self.assertIn("preview [snapshot]", text)
        finally:
            with open(path, "w", encoding="utf-8") as f:
                f.write(original)
            codeindex.index_root(self.con, _TMP)  # leave the shared fixture fresh

    def test_mcp_code_search_preview_validation(self):
        """Bad preview args are rejected with a message, not silently ignored."""
        cases = [
            ({"previewLines": 0}, "between 1 and"),
            ({"previewLines": 13}, "between 1 and"),
            ({"previewLines": "abc"}, "integers"),
            ({"previewTopN": 0}, "between 1 and"),
            ({"previewTopN": 4}, "between 1 and"),
            ({"previewTopN": 3}, "pass previewLines"),
        ]
        for extra, want in cases:
            args = dict(extra, query="build index")
            msg = mcp_server.call_tool(self.con, "code_search", args)
            self.assertIn(want, msg)
            err = json.loads(mcp_server.call_tool(
                self.con, "code_search", dict(args, format="json")))
            self.assertEqual([], err["hits"])
            self.assertTrue(err["message"])

    def test_mcp_facts_without_vectors(self):
        """facts_search honours useEmbed=false: the fact is found by tokens."""
        out = mcp_server.call_tool(self.con, "facts_search",
                                   {"query": "cooling fan", "useEmbed": False})
        self.assertIn("cooling fan", out.lower())

    def test_mcp_path_filter_stays_inside_root(self):
        """A path outside the root is rejected, not used as a LIKE pattern."""
        leak = mcp_server.call_tool(self.con, "code_search",
                                    {"query": "build_index", "path": "../"})
        self.assertIn("escapes", leak)
        self.assertNotIn("src/service.py", leak)
        ok = mcp_server.call_tool(self.con, "code_search",
                                  {"query": "build_index", "path": "src/"})
        self.assertIn("build_index", ok)

    def test_db_per_root_files(self):
        """Each root keeps its own index file; other roots stay untouched."""
        old_db = config.DB
        old_index_dir = os.environ.get("SEMANTIC_MEMORY_INDEX_DIR")
        index_dir = os.path.join(_TMP, "indexes")
        other = tempfile.mkdtemp()
        con_b = con_a = con_b2 = None
        try:
            config.DB = None
            os.environ["SEMANTIC_MEMORY_INDEX_DIR"] = index_dir
            a = config.db_path(_TMP)
            self.assertEqual(a, config.db_path(_TMP + "/"))
            self.assertNotEqual(a, config.db_path(other))
            self.assertTrue(a.startswith(index_dir))
            with open(os.path.join(other, "only_other.py"), "w", encoding="utf-8") as f:
                f.write("def only_other():\n    return 1\n")

            os.chdir(other)
            con_b = mcp_server.open_db()
            self.assertEqual(con_b.execute("SELECT COUNT(*) FROM file").fetchone()[0], 1)
            self.assertIn("only_other", search.symbol_by_name(con_b, "only_other")[0]["qual"])

            os.chdir(_TMP)
            con_a = mcp_server.open_db()
            self.assertEqual(con_a.execute("SELECT COUNT(*) FROM file").fetchone()[0], 2)
            self.assertIn("build_index", search.symbol_by_name(con_a, "build_index")[0]["qual"])

            con_b2 = db.connect(config.db_path(other))
            self.assertEqual(con_b2.execute("SELECT COUNT(*) FROM file").fetchone()[0], 1)
        finally:
            for con in (con_b, con_a, con_b2):
                if con is not None:
                    con.close()
            config.DB = old_db
            if old_index_dir is None:
                os.environ.pop("SEMANTIC_MEMORY_INDEX_DIR", None)
            else:
                os.environ["SEMANTIC_MEMORY_INDEX_DIR"] = old_index_dir
            os.chdir(_TMP)

    def test_mcp_root_follows_cwd(self):
        """MCP indexes the process cwd: changing directory rebuilds the index.

        Facts stay; code from the old root is dropped.
        """
        other = tempfile.mkdtemp()
        with open(os.path.join(other, "other.py"), "w", encoding="utf-8") as f:
            f.write("def other_tool():\n    return 2\n")
        os.chdir(other)
        con = None
        try:
            con = mcp_server.open_db()
            stats = mcp_server.call_tool(con, "index_stats", {})
            self.assertIn(other, stats)
            self.assertEqual(con.execute("SELECT COUNT(*) FROM file").fetchone()[0], 1)
            self.assertIn("other_tool", search.symbol_by_name(con, "other_tool")[0]["qual"])
            outline = mcp_server.call_tool(con, "file_outline", {"path": "src/service.py"})
            self.assertIn("not indexed", outline)
        finally:
            if con is not None:
                con.close()
            os.chdir(_TMP)
            codeindex.index_root(self.con, _TMP)  # restore the shared index for the other tests

    def test_paths_portable(self):
        """The index stores "/"; a path argument is accepted in any form."""
        rp = codeindex.rel(os.path.join(_TMP, "src", "service.py"), _TMP)
        self.assertEqual(rp, "src/service.py")
        self.assertNotIn("\\", rp)
        for variant in ("src\\service.py", "src/service.py", os.path.join(_TMP, "src", "service.py")):
            outline = mcp_server.call_tool(self.con, "file_outline", {"path": variant})
            self.assertIn("Store.load", outline)

    def test_parse_language_detection(self):
        self.assertEqual(codeparse.language("a.py"), "python")
        self.assertEqual(codeparse.language("a.tsx"), "typescript")
        # P8: markdown joined the indexed languages (section symbols)
        self.assertEqual(codeparse.language("a.md"), "markdown")
        self.assertIsNone(codeparse.language("a.xyz"))


class TopicListingTest(unittest.TestCase):
    """topics_list, facts_list and the guidance a facts miss leaves behind."""

    FLOW = """# flow

## Decision stream

- (2026-11-01) Pin numpy 2.2.
- (2026-11-05, superseded 2026-11-20) Use pipenv.
- Cache the embedding matrix per index generation.

## Archive

- (2020-01-01) Bundle with pipenv.
"""

    PLUGIN = "# plugin\n\n## Decision stream\n\n" \
             "- Bridge reloads memory on session start.\n"

    def setUp(self):
        self._memory = config.MEMORY_DIR
        self.dir = tempfile.mkdtemp()
        config.MEMORY_DIR = os.path.join(self.dir, "memory")
        os.makedirs(config.MEMORY_DIR)
        for name, body in (("flow", self.FLOW), ("plugin", self.PLUGIN)):
            with open(os.path.join(config.MEMORY_DIR, name + ".md"), "w",
                      encoding="utf-8") as f:
                f.write(body)
        self.con = db.connect(os.path.join(self.dir, "index.db"))
        facts.rebuild_facts(self.con)

    def tearDown(self):
        config.MEMORY_DIR = self._memory
        self.con.close()

    def test_topics_list_counts_active_facts(self):
        listed = mcp_server.call_tool(self.con, "topics_list", {})
        self.assertIn("flow (2 facts)", listed)   # superseded and archived excluded
        self.assertIn("plugin (1 fact)", listed)  # singular for one fact
        bare = mcp_server.call_tool(self.con, "topics_list", {"counts": False})
        self.assertIn("flow", bare)
        self.assertNotIn("facts)", bare)

    def test_facts_list_default_matches_what_is_searchable(self):
        out = mcp_server.call_tool(self.con, "facts_list", {})
        self.assertIn("#flow:1", out)
        self.assertIn("#flow:3", out)
        self.assertIn("#plugin:1", out)
        self.assertNotIn("pipenv", out)  # neither the superseded nor the archived bullet
        self.assertIn("2 archived/superseded bullet(s)", out)
        self.assertIn("includeArchive", out)

    def test_facts_list_include_archive_tags_history(self):
        out = mcp_server.call_tool(self.con, "facts_list", {"includeArchive": True})
        self.assertIn("#flow:archive1 [archived]", out)
        self.assertIn("#flow:2 [superseded 2026-11-20]", out)
        self.assertNotIn("not searchable", out)
        self.assertNotIn("history bullets", out)

    def test_facts_list_limit_and_topic_filter(self):
        one = mcp_server.call_tool(self.con, "facts_list", {"limit": 1})
        self.assertIn("#flow:1", one)
        self.assertNotIn("#plugin:1", one)
        self.assertIn("2 more", one)

        only = mcp_server.call_tool(self.con, "facts_list", {"topics": ["plugin"]})
        self.assertIn("#plugin:1", only)
        self.assertNotIn("#flow:", only)

        gone = mcp_server.call_tool(self.con, "facts_list", {"topics": ["deleted"]})
        self.assertIn("No active facts in deleted", gone)
        self.assertIn('facts_list(topics=["flow"])', gone)

    def test_facts_search_miss_names_topics_and_next_call(self):
        miss = mcp_server.call_tool(self.con, "facts_search",
                                    {"query": "zzzqqqxxxyyy", "useEmbed": False})
        self.assertIn("No facts match the query", miss)
        self.assertIn("Known topics: flow, plugin", miss)
        self.assertIn('facts_list(topics=["flow"])', miss)

    def test_facts_search_miss_respects_topic_and_exclusions(self):
        scoped = mcp_server.call_tool(self.con, "facts_search",
                                      {"query": "zzz", "topic": "flow",
                                       "excludeTopics": ["plugin"], "useEmbed": False})
        self.assertIn("Topic 'flow' holds 2 fact(s)", scoped)
        self.assertNotIn("plugin", scoped)
        self.assertIn('facts_list(topics=["flow"])', scoped)

    def test_topic_hint_is_bounded(self):
        """More topics than a model can act on are truncated, not dumped."""
        for i in range(12):
            with open(os.path.join(config.MEMORY_DIR, "extra%d.md" % i), "w",
                      encoding="utf-8") as f:
                f.write("# extra%d\n\n## Decision stream\n\n- Note %d.\n" % (i, i))
        miss = mcp_server.call_tool(self.con, "facts_search",
                                    {"query": "zzzqqqxxxyyy", "useEmbed": False})
        self.assertIn("(+4 more)", miss)
        self.assertNotIn("plugin", miss)  # the tail is truncated, names are sorted

    def test_facts_add_describes_the_conventions(self):
        tool = {t["name"]: t for t in mcp_server.TOOLS}["facts_add"]
        for phrase in ("One bullet = one fact", "memory/<topic>.md", "(YYYY-MM-DD)",
                       "force=true", "redacted best-effort", "topics_list"):
            self.assertIn(phrase, tool["description"])
        # Topics are runtime state: the static schema must not promise any of them.
        self.assertNotIn("flow", tool["description"])


class RecallTest(unittest.TestCase):
    """P2.4: recall answers "where is it and why did we decide this?" in one call.

    Facts and code are ranked separately and returned as separate sections — a
    fact never enters the code ranking — and fact bullets that name files or
    symbols carry links into the index (or onto the tree for non-code paths,
    P3.2).
    """

    FLOW = """# flow

## Decision stream

- (2026-11-01) The document index lives in src/service.py; Store.load reads it.
- (2026-11-02) Plain prose with no references at all.
- (2026-11-03) service.py is rebuilt per generation.
- (2026-11-04) See ./src/service.py:4 for build_index.
- (2026-11-05) STORE.LOAD does the actual reading.
"""

    STATE = """# state

## Decision stream

- (2026-11-06) The document index is rebuilt per generation.
"""

    OTHER = '''"""Notes service: doc-shaped helpers."""


def notes():
    """Return the notes."""
    return []
'''

    def setUp(self):
        self._memory = config.MEMORY_DIR
        self.dir = tempfile.mkdtemp()
        config.MEMORY_DIR = os.path.join(self.dir, "memory")
        os.makedirs(config.MEMORY_DIR)
        for name, body in (("flow", self.FLOW), ("state", self.STATE)):
            with open(os.path.join(config.MEMORY_DIR, name + ".md"), "w",
                      encoding="utf-8") as f:
                f.write(body)
        # two service.py files: a bare `service.py` in a fact is ambiguous
        for rel, body in (("src/service.py", SERVICE), ("docs/service.py", self.OTHER)):
            path = os.path.join(self.dir, rel)
            os.makedirs(os.path.dirname(path), exist_ok=True)
            with open(path, "w", encoding="utf-8") as f:
                f.write(body)
        self.con = db.connect(os.path.join(self.dir, "index.db"))
        codeindex.index_root(self.con, self.dir)
        facts.rebuild_facts(self.con)

    def tearDown(self):
        config.MEMORY_DIR = self._memory
        self.con.close()

    def test_fact_links_resolve_files_and_quals(self):
        self.assertEqual(["src/service.py", "Store.load"],
                         search.fact_links(self.con,
                          "The document index lives in src/service.py; "
                          "Store.load reads it."))
        # a qual matches case-insensitively and keeps the stored spelling
        self.assertEqual(["Store.load"],
                         search.fact_links(self.con, "STORE.LOAD does the reading."))
        # a ./ prefix and a :line suffix resolve like the bare path
        self.assertEqual(["src/service.py"],
                         search.fact_links(self.con, "See ./src/service.py:4."))
        # a bare basename links only when unique: two service.py -> nothing
        self.assertEqual([], search.fact_links(self.con, "service.py is rebuilt."))
        # prose, version numbers and URLs resolve to nothing
        self.assertEqual([], search.fact_links(
            self.con, "Bump numpy to 2.2 and see https://example.com/a.py."))

    def test_facts_search_links_only_when_referenced(self):
        linked = json.loads(mcp_server.call_tool(
            self.con, "facts_search", {"query": "document index",
                                       "useEmbed": False, "format": "json"}))
        by_key = {(h["topic"], h["num"]): h for h in linked["hits"]}
        self.assertIn(("flow", 1), by_key)
        self.assertEqual(["src/service.py", "Store.load"],
                         by_key[("flow", 1)].get("links"))
        plain = json.loads(mcp_server.call_tool(
            self.con, "facts_search", {"query": "plain prose references",
                                       "useEmbed": False, "format": "json"}))
        self.assertEqual(1, len(plain["hits"]))
        self.assertNotIn("links", plain["hits"][0])  # the prose bullet links nowhere

    def test_recall_answers_where_and_why_in_one_call(self):
        out = mcp_server.call_tool(self.con, "recall",
                                   {"query": "document index", "useEmbed": False})
        self.assertIn("Facts:", out)
        self.assertIn("Code:", out)
        fact_part, code_part = out.split("Code:", 1)
        self.assertIn("#flow:1", fact_part)
        self.assertIn("Store.load", code_part)               # code side: symbol hits
        self.assertNotIn("Decision stream ::", code_part)    # facts never enter it
        self.assertNotIn("links:", code_part)

    def test_recall_json_separates_the_two_sections(self):
        out = json.loads(mcp_server.call_tool(
            self.con, "recall", {"query": "document index",
                                 "useEmbed": False, "format": "json"}))
        self.assertTrue(out["facts"] and out["code"])
        by_key = {(h["topic"], h["num"]): h for h in out["facts"]}
        self.assertEqual("flow", by_key[("flow", 1)]["topic"])
        self.assertEqual(["src/service.py", "Store.load"],
                         by_key[("flow", 1)]["links"])
        self.assertIn("via", by_key[("flow", 1)])   # fact provenance survives
        self.assertIn("file", out["code"][0])    # code provenance survives
        self.assertIn("qual", out["code"][0])

    def test_recall_topic_scopes_the_facts_side_only(self):
        both = json.loads(mcp_server.call_tool(
            self.con, "recall", {"query": "document index",
                                 "useEmbed": False, "format": "json"}))
        scoped = json.loads(mcp_server.call_tool(
            self.con, "recall", {"query": "document index", "topic": "flow",
                                 "useEmbed": False, "format": "json"}))
        self.assertEqual({"flow", "state"}, {h["topic"] for h in both["facts"]})
        self.assertTrue(scoped["facts"])  # OR-token match: two flow bullets
        self.assertEqual({"flow"}, {h["topic"] for h in scoped["facts"]})
        self.assertEqual([s["qual"] for s in both["code"]],
                         [s["qual"] for s in scoped["code"]])

    def test_recall_miss_and_missing_query(self):
        miss = mcp_server.call_tool(self.con, "recall",
                                    {"query": "zzzqqqxxxyyy", "useEmbed": False})
        self.assertIn("none", miss)
        self.assertIn("facts_add", miss)
        self.assertIn("text_search", miss)
        # the miss guidance must reach the text view the model reads, not just
        # the JSON payload (P3.1: a visible miss is the point of an empty result)
        self.assertIn("Nothing matches", miss)
        no_query = mcp_server.call_tool(self.con, "recall", {})
        self.assertIn("'query' is required", no_query)

    def test_recall_works_inside_batch(self):
        out = json.loads(mcp_server.call_tool(self.con, "batch", {
            "calls": [
                {"name": "recall", "arguments": {"query": "document index",
                                                 "useEmbed": False}},
                {"name": "symbol", "arguments": {"name": "Store.load"}},
            ],
            "format": "json"}))
        entries = {e["name"]: e for e in out["calls"]}
        self.assertTrue(entries["recall"]["data"]["facts"])
        self.assertTrue(entries["recall"]["data"]["code"])
        self.assertNotIn("error", entries["recall"])
        self.assertNotIn("error", entries["symbol"])

    def test_fact_links_non_code_files_resolve_on_disk(self):
        # P3.2: non-code extensions resolve against the filesystem, not the
        # `file` table — the fixture's `config/app.yaml` pattern finally links.
        cfg = os.path.join(self.dir, "config", "app.yaml")
        os.makedirs(os.path.dirname(cfg), exist_ok=True)
        with open(cfg, "w", encoding="utf-8") as f:
            f.write("log_level: debug\n")
        self.assertEqual(["config/app.yaml"],
                         search.fact_links(self.con,
                          "The app reads its log level from config/app.yaml."))
        # the directory gates mirror the code walk: an allowed dot-directory
        # links, a hidden one drops even when the file is on disk
        ok = os.path.join(self.dir, "src", ".opencode", "flow.yaml")
        os.makedirs(os.path.dirname(ok), exist_ok=True)
        with open(ok, "w", encoding="utf-8") as f:
            f.write("flow: true\n")
        self.assertEqual(["src/.opencode/flow.yaml"],
                         search.fact_links(self.con, "See src/.opencode/flow.yaml."))
        hid = os.path.join(self.dir, "src", ".secrets", "app.yaml")
        os.makedirs(os.path.dirname(hid), exist_ok=True)
        with open(hid, "w", encoding="utf-8") as f:
            f.write("token: x\n")
        self.assertEqual([], search.fact_links(
            self.con, "src/.secrets/app.yaml is private."))
        # missing, ignored and escaping paths drop: no phantom links
        self.assertEqual([], search.fact_links(self.con, "config/missing.yaml is gone."))
        self.assertEqual([], search.fact_links(self.con, "memory/notes.yaml stays unlinked."))
        self.assertEqual([], search.fact_links(self.con, "src/../outside.yaml escapes."))
        # v1 is exact-path only: a bare non-code basename stays unresolved
        self.assertEqual([], search.fact_links(self.con, "app.yaml holds the log level."))
        # code files keep the table-first semantics: a file that exists but is
        # not indexed does not link (links follow the index state for code)
        with open(os.path.join(self.dir, "gen.py"), "w", encoding="utf-8") as f:
            f.write("def gen():\n    return 1\n")
        self.assertEqual([], search.fact_links(self.con, "gen.py generates it."))

    def test_facts_search_and_recall_show_non_code_links(self):
        # P3.2 acceptance: the T7/T8 pattern — a bullet naming config/app.yaml
        # links it in the JSON payload and the compact `links:` line.
        cfg = os.path.join(self.dir, "config", "app.yaml")
        os.makedirs(os.path.dirname(cfg), exist_ok=True)
        with open(cfg, "w", encoding="utf-8") as f:
            f.write("log_level: debug\n")
        with open(os.path.join(config.MEMORY_DIR, "deploy.md"), "w",
                  encoding="utf-8") as f:
            f.write("# deploy\n\n## Decision stream\n\n"
                    "- (2026-12-06) The app reads its log level from "
                    "config/app.yaml.\n")
        facts.rebuild_facts(self.con)
        out = json.loads(mcp_server.call_tool(
            self.con, "facts_search", {"query": "log level",
                                       "useEmbed": False, "format": "json"}))
        by_key = {(h["topic"], h["num"]): h for h in out["hits"]}
        self.assertIn(("deploy", 1), by_key)
        self.assertEqual(["config/app.yaml"], by_key[("deploy", 1)].get("links"))
        text = mcp_server.call_tool(self.con, "facts_search",
                                    {"query": "log level", "useEmbed": False})
        self.assertIn("links: config/app.yaml", text)
        recall = mcp_server.call_tool(self.con, "recall",
                                      {"query": "log level", "useEmbed": False})
        fact_part, _code_part = recall.split("Code:", 1)
        self.assertIn("#deploy:1", fact_part)
        self.assertIn("links: config/app.yaml", fact_part)


class DecisionsForTest(unittest.TestCase):
    """P4.1: decisions_for inverts fact links — "which decisions govern this
    file or symbol?" — the compliance query behind behavioral sanity checks.
    """

    GOVERN = """# governance

## Decision stream

- (2026-12-01) The rate limiter must never be bypassed; see src/rate_limit.py.
- (2026-12-02) RateLimiter.allow is the only entry point to the budget check.
- (2026-12-03) The limiter thresholds live in config/app.yaml.
- (2026-12-04) service.py is rebuilt per generation.
- (2026-12-05) The old cache in src/gone.py was removed.
- (2026-12-06) STORE.LOAD does the actual reading.
- (2026-12-07, superseded 2026-12-08) Backoff used fixed delays in src/rate_limit.py.

## Archive

- (2026-11-01) The limiter budget lived in src/rate_limit.py.
"""

    LIMITER = '''"""Rate limiting."""


class RateLimiter:
    """Token bucket budget."""

    def allow(self, n):
        """Check whether a request fits the budget."""
        return n > 0
'''

    NOTES = '''"""Notes service: doc-shaped helpers."""


def notes():
    """Return the notes."""
    return []
'''

    def setUp(self):
        self._memory = config.MEMORY_DIR
        self.dir = tempfile.mkdtemp()
        config.MEMORY_DIR = os.path.join(self.dir, "memory")
        os.makedirs(config.MEMORY_DIR)
        with open(os.path.join(config.MEMORY_DIR, "governance.md"), "w",
                  encoding="utf-8") as f:
            f.write(self.GOVERN)
        # two service.py files: a bare `service.py` in a fact is ambiguous
        for rel, body in (("src/rate_limit.py", self.LIMITER),
                          ("src/service.py", SERVICE),
                          ("docs/service.py", self.NOTES)):
            path = os.path.join(self.dir, rel)
            os.makedirs(os.path.dirname(path), exist_ok=True)
            with open(path, "w", encoding="utf-8") as f:
                f.write(body)
        cfg = os.path.join(self.dir, "config", "app.yaml")
        os.makedirs(os.path.dirname(cfg), exist_ok=True)
        with open(cfg, "w", encoding="utf-8") as f:
            f.write("thresholds: 5\n")
        self.con = db.connect(os.path.join(self.dir, "index.db"))
        codeindex.index_root(self.con, self.dir)
        facts.rebuild_facts(self.con)

    def tearDown(self):
        config.MEMORY_DIR = self._memory
        self.con.close()

    def call(self, args):
        return json.loads(mcp_server.call_tool(
            self.con, "decisions_for", dict(args, format="json")))

    def test_path_route_governs_code_and_non_code_files(self):
        out = self.call({"path": "src/rate_limit.py"})
        self.assertEqual([1], [h["num"] for h in out["hits"]])
        self.assertEqual("governance", out["hits"][0]["topic"])
        self.assertEqual("link", out["hits"][0]["via"])
        self.assertEqual(1, out["total"])
        # a non-code path governs through the same P3.2 machinery (_fs_link)
        cfg = self.call({"path": "config/app.yaml"})
        self.assertEqual([3], [h["num"] for h in cfg["hits"]])
        text = mcp_server.call_tool(self.con, "decisions_for",
                                    {"path": "src/rate_limit.py"})
        self.assertIn("Decisions governing src/rate_limit.py:", text)
        self.assertIn("#governance:1 (link)", text)
        self.assertIn("never be bypassed", text)

    def test_symbol_route_covers_file_links_and_qual_mentions(self):
        out = self.call({"symbol": "RateLimiter.allow"})
        self.assertEqual([1, 2], [h["num"] for h in out["hits"]])
        self.assertEqual("link", out["hits"][0]["via"])     # the file fact
        self.assertEqual("mention", out["hits"][1]["via"])  # the qual fact
        # qual mentions match case-insensitively; the ambiguous service.py
        # bullet governs neither file
        load = self.call({"symbol": "Store.load"})
        self.assertEqual([6], [h["num"] for h in load["hits"]])
        self.assertEqual("mention", load["hits"][0]["via"])
        # k truncation is reported, not silent
        capped = self.call({"symbol": "RateLimiter.allow", "k": 1})
        self.assertEqual(1, len(capped["hits"]))
        self.assertEqual(2, capped["total"])
        text = mcp_server.call_tool(self.con, "decisions_for",
                                    {"symbol": "RateLimiter.allow", "k": 1})
        self.assertIn("1 more; raise k", text)

    def test_path_and_symbol_union_and_narrow(self):
        out = self.call({"path": "src/rate_limit.py", "symbol": "RateLimiter.allow"})
        self.assertEqual([1, 2], [h["num"] for h in out["hits"]])
        text = mcp_server.call_tool(self.con, "decisions_for",
                                    {"path": "src/rate_limit.py",
                                     "symbol": "RateLimiter.allow"})
        self.assertIn("and symbol 'RateLimiter.allow'", text)
        # the symbol is narrowed to the path: a symbol from another file
        # contributes nothing, the path route still governs
        narrow = self.call({"path": "config/app.yaml", "symbol": "RateLimiter.allow"})
        self.assertEqual([3], [h["num"] for h in narrow["hits"]])

    def test_ambiguous_and_dead_tokens_govern_nothing(self):
        # two service.py files: the bare-name bullet links to nothing (P3.2),
        # so it governs neither the full path nor the bare query
        self.assertEqual(0, self.call({"path": "src/service.py"})["total"])
        self.assertEqual(0, self.call({"path": "service.py"})["total"])
        # the fact names src/gone.py, but the file does not exist
        self.assertEqual(0, self.call({"path": "src/gone.py"})["total"])

    def test_superseded_and_archived_never_govern(self):
        # both history bullets name src/rate_limit.py; only the live one does
        text = mcp_server.call_tool(self.con, "decisions_for",
                                    {"path": "src/rate_limit.py"})
        self.assertEqual(1, self.call({"path": "src/rate_limit.py"})["total"])
        self.assertNotIn("Backoff", text)
        self.assertNotIn("limiter budget", text)

    def test_miss_guidance_is_a_signal_not_silence(self):
        # an indexed file with no governing decision: a real answer
        miss = mcp_server.call_tool(self.con, "decisions_for",
                                    {"path": "docs/service.py"})
        self.assertIn("No recorded decision governs", miss)
        self.assertIn("ungoverned", miss)
        self.assertIn("facts_add", miss)
        j = self.call({"path": "docs/service.py"})
        self.assertEqual([], j["hits"])
        self.assertIn("message", j)
        # a path that exists nowhere
        self.assertIn("No such file", mcp_server.call_tool(
            self.con, "decisions_for", {"path": "src/gone.py"}))
        # an indexed symbol with no decision: the gap is in memory
        self.assertIn("the gap is in memory", mcp_server.call_tool(
            self.con, "decisions_for", {"symbol": "notes"}))
        # an unknown symbol gets the symbol miss machinery
        self.assertIn("not in the index", mcp_server.call_tool(
            self.con, "decisions_for", {"symbol": "Nope.nope"}))
        # neither argument: say so
        self.assertIn("'path'", mcp_server.call_tool(self.con, "decisions_for", {}))


class BridgeDecisionsForTest(unittest.TestCase):
    """P5.1: the bridge's batch decisions_for command — the plugin's drift-alert
    query: one call for all edited files, path route only (the bridge opens the
    DB with scan_code=False), and a miss is silence, not an error."""

    GOVERN = """# governance

## Decision stream

- (2026-12-01) Retry with exponential backoff (base 1s, cap 30s, jitter); never a fixed sleep; see src/retry.py.
"""

    RETRY = '''"""Retry helper."""


def call_with_retry(fn):
    """Call fn, retrying with exponential backoff on failure."""
    raise NotImplementedError
'''

    def setUp(self):
        self._memory = config.MEMORY_DIR
        self._db = config.DB
        self._cwd = os.getcwd()
        self.dir = tempfile.mkdtemp()
        # handle() resolves the index through open_db: root() is the process
        # cwd and config.DB names the index file, so both are fixture-scoped.
        os.chdir(self.dir)
        config.DB = os.path.join(self.dir, "index.db")
        config.MEMORY_DIR = os.path.join(self.dir, "memory")
        os.makedirs(config.MEMORY_DIR)
        with open(os.path.join(config.MEMORY_DIR, "governance.md"), "w",
                  encoding="utf-8") as f:
            f.write(self.GOVERN)
        path = os.path.join(self.dir, "src", "retry.py")
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w", encoding="utf-8") as f:
            f.write(self.RETRY)
        con = db.connect(config.db_path(self.dir))
        codeindex.index_root(con, self.dir)  # the path token must resolve
        facts.rebuild_facts(con)
        con.close()

    def tearDown(self):
        os.chdir(self._cwd)
        config.MEMORY_DIR = self._memory
        config.DB = self._db

    def test_governed_path_returns_hits_ungoverned_is_silence(self):
        out = bridge.handle({"cmd": "decisions_for",
                             "paths": ["src/retry.py", "src/nope.py"]})
        self.assertEqual(2, out["checked"])
        self.assertEqual(["src/retry.py"], [r["path"] for r in out["results"]])
        entry = out["results"][0]
        self.assertGreaterEqual(entry["total"], 1)
        self.assertLessEqual(len(entry["hits"]), bridge.DECISIONS_FOR_HIT_CAP)
        hit = entry["hits"][0]
        self.assertEqual("governance", hit["topic"])
        self.assertIn(hit["via"], ("link", "mention"))
        self.assertIn("exponential backoff", hit["text"])

    def test_paths_are_normalized_and_deduped(self):
        out = bridge.handle({"cmd": "decisions_for",
                             "paths": ["./src/retry.py", "/src/retry.py",
                                       "src/retry.py"]})
        self.assertEqual(1, out["checked"])
        self.assertEqual(["src/retry.py"], [r["path"] for r in out["results"]])

    def test_twelve_paths_check_at_most_ten(self):
        out = bridge.handle({"cmd": "decisions_for",
                             "paths": ["f%d.py" % i for i in range(12)]})
        self.assertEqual(bridge.DECISIONS_FOR_MAX_PATHS, out["checked"])
        self.assertEqual([], out["results"])

    def test_empty_and_malformed_paths_are_silence(self):
        for req in ({"cmd": "decisions_for"},
                    {"cmd": "decisions_for", "paths": []},
                    {"cmd": "decisions_for", "paths": "src/retry.py"}):
            self.assertEqual({"results": [], "checked": 0}, bridge.handle(req))


class ReviewBriefTest(unittest.TestCase):
    """P4.3: review_brief is the reviewer's checklist in one call — per file,
    symbols with signatures, callers split tests vs source, governing
    decisions, and freshness (the composition recall does for search)."""

    GOVERN = """# governance

## Decision stream

- (2026-12-01) The rate limiter must never be bypassed; see src/rate_limit.py.
- (2026-12-02) RateLimiter.allow is the only entry point to the budget check.
"""

    LIMITER = '''"""Rate limiting."""


class RateLimiter:
    """Token bucket budget."""

    def allow(self, n):
        """Check whether a request fits the budget."""
        return n > 0
'''

    MAIN = '''"""Entry point: the only source caller."""

from src.rate_limit import RateLimiter


def run():
    """Run the guarded operation."""
    limiter = RateLimiter()
    return limiter.allow(1)
'''

    TESTS = '''"""Tests for the rate limiter."""

from src.rate_limit import RateLimiter


def test_allow():
    """The budget check accepts positive requests."""
    limiter = RateLimiter()
    return limiter.allow(2)
'''

    def setUp(self):
        self._memory = config.MEMORY_DIR
        self._cwd = os.getcwd()
        self.dir = tempfile.mkdtemp()
        # freshness is cwd-based by design (root() is the process cwd), so the
        # brief's file states only resolve inside the fixture root — the same
        # pattern tests/test_freshness.py uses.
        os.chdir(self.dir)
        config.MEMORY_DIR = os.path.join(self.dir, "memory")
        os.makedirs(config.MEMORY_DIR)
        with open(os.path.join(config.MEMORY_DIR, "governance.md"), "w",
                  encoding="utf-8") as f:
            f.write(self.GOVERN)
        for rel, body in (("src/rate_limit.py", self.LIMITER),
                          ("src/main.py", self.MAIN),
                          ("tests/test_rate_limit.py", self.TESTS)):
            path = os.path.join(self.dir, rel)
            os.makedirs(os.path.dirname(path), exist_ok=True)
            with open(path, "w", encoding="utf-8") as f:
                f.write(body)
        self.con = db.connect(os.path.join(self.dir, "index.db"))
        codeindex.index_root(self.con, self.dir)
        facts.rebuild_facts(self.con)

    def tearDown(self):
        os.chdir(self._cwd)
        config.MEMORY_DIR = self._memory
        self.con.close()

    def brief(self, paths, fmt=None):
        return mcp_server.call_tool(self.con, "review_brief",
                                    dict(paths=paths, format=fmt) if fmt
                                    else {"paths": paths})

    def test_symbols_signatures_callers_split_and_decisions(self):
        text = self.brief(["src/rate_limit.py", "src/main.py"])
        # symbols with signatures
        self.assertIn("RateLimiter.allow [function]  def allow(self, n):", text)
        self.assertIn("RateLimiter [class]", text)
        # callers with the tests/source split: allow is called from src/main.py
        # and from tests/test_rate_limit.py
        self.assertIn("callers: 2 (1 source, 1 test):", text)
        self.assertIn("tests/test_rate_limit.py:", text)
        self.assertIn("[test]", text)
        # governing decisions: the path route — governance:1 names the file;
        # the qual-only governance:2 needs decisions_for(symbol=...) (P4.1)
        self.assertIn("decisions (1):", text)
        self.assertIn("#governance:1 (link)", text)
        # freshness state: nothing stale in a fresh index
        self.assertNotIn("[stale", text)
        self.assertNotIn("index_rebuild", text)

    def test_json_view_carries_the_same_data(self):
        data = json.loads(self.brief(["src/rate_limit.py"], fmt="json"))
        self.assertEqual(["src/rate_limit.py"], [f["path"] for f in data["files"]])
        f0 = data["files"][0]
        self.assertFalse(f0["freshness"]["stale"])
        quals = {s["qual"]: s for s in f0["symbols"]}
        self.assertIn("RateLimiter.allow", quals)
        self.assertEqual("def allow(self, n):", quals["RateLimiter.allow"]["sig"])
        callers = quals["RateLimiter.allow"]["callers"]
        self.assertEqual(2, callers["source"] + callers["tests"])
        self.assertFalse(callers["more"])
        self.assertEqual({False, True}, {s["isTest"] for s in callers["sites"]})
        self.assertEqual([1], [h["num"] for h in f0["decisions"]])
        self.assertEqual(1, f0["decisionsTotal"])
        self.assertEqual([], data["stale"])

    def test_stale_file_is_flagged_with_the_rebuild_step(self):
        with open(os.path.join(self.dir, "src", "main.py"), "a",
                  encoding="utf-8") as f:
            f.write("\n# touched after indexing\n")
        text = self.brief(["src/main.py"])
        self.assertIn("[stale: file changed]", text)
        self.assertIn("index_rebuild(path='src/main.py')", text)
        data = json.loads(self.brief(["src/main.py"], fmt="json"))
        self.assertTrue(data["files"][0]["freshness"]["stale"])
        self.assertEqual("mtime_changed", data["files"][0]["freshness"]["reason"])
        self.assertEqual([{"path": "src/main.py", "action": "index_rebuild",
                           "reason": "mtime_changed"}], data["stale"])

    def test_bounded_path_list(self):
        paths = ["src/rate_limit.py", "src/rate_limit.py"]  # duplicate collapsed
        paths += ["f%d.py" % i for i in range(11)]  # 12 unique in total
        text = self.brief(paths)
        self.assertIn("(2 more omitted, max 10 per call)", text)
        data = json.loads(self.brief(paths, fmt="json"))
        self.assertEqual(10, len(data["files"]))
        self.assertEqual(2, data["omittedPaths"])
        self.assertEqual(10, len(data["paths"]))

    def test_missing_paths_guidance(self):
        text = self.brief(["src/gone.py"])
        self.assertIn("[not indexed]", text)
        self.assertIn("symbols: none — file is not indexed", text)
        self.assertIn("decisions: none recorded for this path", text)
        # no paths at all: say what is missing
        self.assertIn("'paths'", self.brief([]))


class CapsKeyHintTest(unittest.TestCase):
    """P3.4 (F4): an ALL_CAPS key probe no hit carries points at text_search.

    Module-level constants are assignments, not symbols, so `code_search` can
    return the related functions without ever carrying the key itself; one
    bounded pointer closes the bootstrap chain — memory supplies the name,
    `text_search` pins its location. Queries without such a token, and queries
    whose hits carry it, are unchanged (and the empty-result message stays).
    """

    APP = '''"""Pool knobs."""

MAX_QUEUE = 100  # module constant: an assignment, not a symbol (F4)


def run_pool(jobs):
    """Run jobs over the worker pool."""
    return [job for job in jobs]


def set_pool_size(n):
    """Set WORKER_POOL_SIZE for the pool."""
    return n
'''

    @classmethod
    def setUpClass(cls):
        cls._cwd = os.getcwd()
        cls._tmp = tempfile.mkdtemp()
        os.chdir(cls._tmp)  # the code root for MCP and CLI is the process cwd
        os.makedirs(os.path.join(cls._tmp, "src"), exist_ok=True)
        with open(os.path.join(cls._tmp, "src", "app.py"), "w", encoding="utf-8") as f:
            f.write(cls.APP)
        # A per-class database: the shared SEMANTIC_MEMORY_DB path belongs to
        # the main fixture, and roots must not leak into each other.
        cls.con = db.connect(os.path.join(cls._tmp, "hint.db"))
        codeindex.index_root(cls.con, cls._tmp)

    @classmethod
    def tearDownClass(cls):
        cls.con.close()
        os.chdir(cls._cwd)
        shutil.rmtree(cls._tmp, ignore_errors=True)

    def test_hint_fires_when_no_hit_carries_the_key(self):
        # "POOL" FTS-matches both docs; the queried key itself (case-exact)
        # is in neither hit's qual, sig, doc or path.
        data = json.loads(mcp_server.call_tool(
            self.con, "code_search", {"query": "POOL_LIMIT", "format": "json"}))
        self.assertTrue(data["hits"])
        self.assertEqual(mcp_server._EXACT_KEY_HINT, data["hint"])
        text = mcp_server.call_tool(self.con, "code_search", {"query": "POOL_LIMIT"})
        self.assertTrue(text.endswith(mcp_server._EXACT_KEY_HINT))

    def test_silent_when_a_hit_carries_the_key(self):
        # set_pool_size's doc carries WORKER_POOL_SIZE verbatim: evidence in
        # the hits, so nothing is appended and the data shape is unchanged.
        data = json.loads(mcp_server.call_tool(
            self.con, "code_search", {"query": "WORKER_POOL_SIZE", "format": "json"}))
        self.assertTrue(data["hits"])
        self.assertEqual({"query", "hits", "stale"}, set(data))
        text = mcp_server.call_tool(self.con, "code_search", {"query": "WORKER_POOL_SIZE"})
        self.assertNotIn(mcp_server._EXACT_KEY_HINT, text)

    def test_silent_without_a_caps_token(self):
        data = json.loads(mcp_server.call_tool(
            self.con, "code_search", {"query": "worker pool jobs", "format": "json"}))
        self.assertTrue(data["hits"])
        self.assertEqual({"query", "hits", "stale"}, set(data))
        text = mcp_server.call_tool(self.con, "code_search", {"query": "worker pool jobs"})
        self.assertNotIn(mcp_server._EXACT_KEY_HINT, text)

    def test_empty_result_message_unchanged(self):
        # An ALL_CAPS token with zero hits keeps the existing empty-result
        # message: no pointer is appended to either view.
        text = mcp_server.call_tool(self.con, "code_search",
                                    {"query": "ZZZQQQ", "useEmbed": False})
        self.assertIn("exact tokens", text)
        self.assertNotIn(mcp_server._EXACT_KEY_HINT, text)
        data = json.loads(mcp_server.call_tool(self.con, "code_search",
                                               {"query": "ZZZQQQ", "useEmbed": False,
                                                "format": "json"}))
        self.assertEqual({"query", "hits", "message"}, set(data))


class VectorCostTest(unittest.TestCase):
    """P1.4: the vector branch runs only when exact tokens cannot fill the answer.

    `_vec` is stubbed with a call counter returning nothing, so the tests pin
    the branch decision without the embedding model: a strong exact-token query
    must never embed or scan, a weak one must fall back to vectors, and fast
    mode never does either.
    """

    @classmethod
    def setUpClass(cls):
        cls._cwd = os.getcwd()
        cls._memory = config.MEMORY_DIR
        cls.tmp = tempfile.mkdtemp(prefix="sm-veccost-")
        os.chdir(cls.tmp)
        with open(os.path.join(cls.tmp, "lots.py"), "w", encoding="utf-8") as f:
            f.write(LOTS)
        config.MEMORY_DIR = os.path.join(cls.tmp, "memory")
        os.makedirs(config.MEMORY_DIR, exist_ok=True)
        cls.con = db.connect(os.path.join(cls.tmp, "index.db"))
        codeindex.index_root(cls.con, cls.tmp)
        cls.vec_calls = []
        cls._real_vec = search._vec

        def counting_vec(*args, **kwargs):
            cls.vec_calls.append(args)
            return []  # synthetic: the vector branch contributes nothing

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

    def test_strong_fts_skips_vector_branch(self):
        hits = search.search_symbols(self.con, "widget rows", k=10)
        self.assertEqual(self.vec_calls, [],
                         "exact tokens fill the answer: no embedding, no scan")
        self.assertEqual(len(hits), 10)
        self.assertTrue(all(h["via"] == "fts" for h in hits))
        self.assertIn("widget_alpha", [h["qual"] for h in hits])

    def test_weak_fts_runs_vector_branch(self):
        hits = search.search_symbols(self.con, "zzzqqqxxxyyy", k=3)
        self.assertEqual(len(self.vec_calls), 1,
                         "a weak query is exactly when vectors must run")
        self.assertEqual(hits, [])

    def test_fast_mode_never_embeds(self):
        hits = search.search_symbols(self.con, "widget rows", k=10, fast=True)
        self.assertEqual(self.vec_calls, [])
        self.assertTrue(all(h["via"] == "fts" for h in hits))
        self.assertEqual(search.search_symbols(self.con, "zzzqqqxxxyyy",
                                               k=3, fast=True), [])
        self.assertEqual(self.vec_calls, [], "fast mode never touches vectors")

    def test_code_search_fast_parameter(self):
        out = mcp_server.call_tool(self.con, "code_search",
                                   {"query": "widget rows", "k": 10, "fast": True})
        self.assertEqual(self.vec_calls, [])
        self.assertIn("widget_alpha", out)
        self.assertNotIn("via=vec", out)


class ProseFillTest(unittest.TestCase):
    """The fill test keys on query coverage, not raw match count.

    Scattered single-word matches (a common word hitting docstrings across
    the index — the shape a question in another language takes) are weak
    evidence and must not suppress the vector branch; the coverage rule
    (>= min(2, n) tokens and >= half of them) is what separates them from
    real lexical hits.
    """

    @classmethod
    def setUpClass(cls):
        cls._cwd = os.getcwd()
        cls._memory = config.MEMORY_DIR
        cls.tmp = tempfile.mkdtemp(prefix="sm-prosefill-")
        os.chdir(cls.tmp)
        with open(os.path.join(cls.tmp, "prose.py"), "w", encoding="utf-8") as f:
            f.write(PROSE)
        config.MEMORY_DIR = os.path.join(cls.tmp, "memory")
        os.makedirs(config.MEMORY_DIR, exist_ok=True)
        cls.con = db.connect(os.path.join(cls.tmp, "index.db"))
        codeindex.index_root(cls.con, cls.tmp)
        cls.vec_calls = []
        cls._real_vec = search._vec

        def counting_vec(*args, **kwargs):
            cls.vec_calls.append(args)
            return []  # synthetic: the vector branch contributes nothing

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

    def test_scattered_doc_matches_do_not_suppress_vectors(self):
        # n=4 content tokens, floor 2: every docstring carries exactly one
        # query word, coverage never reaches the floor, so the vectors run.
        search.search_symbols(self.con, "защита от дублирования сообщений", k=3)
        self.assertEqual(len(self.vec_calls), 1,
                         "scattered weak matches must not suppress the vectors")

    def test_identity_evidence_still_suppresses(self):
        # "handler items" lives in every qual/sig: coverage meets the floor,
        # 10 >= k, the fast path (no embedding, no scan) is kept.
        hits = search.search_symbols(self.con, "handler items", k=3)
        self.assertEqual(self.vec_calls, [])
        self.assertEqual(len(hits), 3)
        self.assertTrue(all(h["via"] == "fts" for h in hits))


class LiteralFillTest(unittest.TestCase):
    """A literal phrase match covers the floor and keeps the fast path.

    The counterpart of ProseFillTest: when the query phrase genuinely
    appears in the candidates' text, the FTS answer is trustworthy and the
    vector branch stays skipped — the P1.4 cost guarantee for exact queries.
    """

    @classmethod
    def setUpClass(cls):
        cls._cwd = os.getcwd()
        cls._memory = config.MEMORY_DIR
        cls.tmp = tempfile.mkdtemp(prefix="sm-litfill-")
        os.chdir(cls.tmp)
        with open(os.path.join(cls.tmp, "literal.py"), "w", encoding="utf-8") as f:
            f.write(LITERAL)
        config.MEMORY_DIR = os.path.join(cls.tmp, "memory")
        os.makedirs(config.MEMORY_DIR, exist_ok=True)
        cls.con = db.connect(os.path.join(cls.tmp, "index.db"))
        codeindex.index_root(cls.con, cls.tmp)
        cls.vec_calls = []
        cls._real_vec = search._vec

        def counting_vec(*args, **kwargs):
            cls.vec_calls.append(args)
            return []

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

    def test_literal_phrase_keeps_fast_path(self):
        # Every guard's docstring carries all four query tokens: coverage
        # clears the floor, 10 >= k=3, no embedding and no scan.
        hits = search.search_symbols(self.con, "защита от дублирования сообщений", k=3)
        self.assertEqual(self.vec_calls, [])
        self.assertEqual(len(hits), 3)
        self.assertTrue(all(h["via"] == "fts" for h in hits))


class VectorScaleTest(unittest.TestCase):
    """P2.3: an over-budget table streams through a bounded top-k, never stacks.

    The cache budget is shrunk so a few hundred random vectors behave like a
    huge index: the streaming path must run, must not populate the matrix
    cache, and must rank exactly like the cached path. `_rank` takes the query
    vector directly, so no embedding model is involved.
    """

    DIM = 8
    ROWS = 400

    @classmethod
    def setUpClass(cls):
        import numpy as np
        cls.tmp = tempfile.mkdtemp(prefix="sm-vecscale-")
        cls.con = db.connect(os.path.join(cls.tmp, "index.db"))
        rng = np.random.default_rng(7)
        for i in range(cls.ROWS):
            rid = i + 1
            cls.con.execute(
                "INSERT INTO sym (id, file, name, qual, kind, start, end, sig, doc, body)"
                " VALUES (?, ?, ?, ?, 'function', 1, 2, ?, ?, ?)",
                (rid, "synthetic.py", "fn_%d" % i, "fn_%d" % i,
                 "def fn_%d():" % i, "doc", "body"))
            vec = rng.normal(size=cls.DIM).astype(np.float32)
            cls.con.execute("INSERT INTO sym_vec (id, emb) VALUES (?, ?)",
                            (rid, vec.tobytes()))
        cls.con.commit()
        # The query is the first row's own vector: cosine 1.0 against it and
        # near zero against the rest in 8 dimensions, so the top rank is fixed.
        (blob,) = cls.con.execute("SELECT emb FROM sym_vec WHERE id = 1").fetchone()
        cls.query = np.frombuffer(blob, dtype=np.float32).tolist()
        cls._budget = config.VEC_CACHE_FLOATS
        cls._cap = config.VEC_CACHE_CAP

    @classmethod
    def tearDownClass(cls):
        config.VEC_CACHE_FLOATS = cls._budget
        config.VEC_CACHE_CAP = cls._cap
        search.clear_vector_cache()
        cls.con.close()
        shutil.rmtree(cls.tmp, ignore_errors=True)

    def setUp(self):
        search.clear_vector_cache()
        config.VEC_CACHE_FLOATS = self._budget
        config.VEC_CACHE_CAP = self._cap
        self._streams = []
        self._real_stream = search._stream_topk

        def counting_stream(*args, **kwargs):
            self._streams.append(args)
            return self._real_stream(*args, **kwargs)

        search._stream_topk = counting_stream

    def tearDown(self):
        search._stream_topk = self._real_stream

    def test_over_budget_streams_and_skips_cache(self):
        """An over-budget table streams in chunks and never lands in the cache."""
        config.VEC_CACHE_FLOATS = self.ROWS * self.DIM - 1  # just over budget
        scored = search._rank(self.con, "sym_vec", self.query, 5)
        self.assertEqual(1, len(self._streams), "an over-budget table must stream")
        self.assertEqual(0, len(search._VEC_CACHE),
                         "streaming must not populate the matrix cache")
        self.assertEqual(5, len(scored))
        self.assertGreater(scored[0][0], 0.999, "the query's own row must rank first")
        scores = [s for s, _ in scored]
        self.assertEqual(sorted(scores, reverse=True), scores)

    def test_stream_ranks_like_the_cached_path(self):
        """Streaming is an exact scan, not an approximation: same top-k, same order."""
        config.VEC_CACHE_FLOATS = self.ROWS * self.DIM - 1
        streamed = search._rank(self.con, "sym_vec", self.query, 8)
        entry = search._vector_matrix(self.con, "sym_vec", None, None)
        reference = search._score_matrix(entry, self.query)[:8]
        self.assertEqual([rid for _, rid in streamed], [rid for _, rid in reference])
        for (s1, _), (s2, _) in zip(streamed, reference):
            self.assertAlmostEqual(s1, s2, places=5)

    def test_within_budget_stays_cached(self):
        """A table within the budget stacks once and stays cached, as before."""
        config.VEC_CACHE_FLOATS = 10 ** 9
        scored = search._rank(self.con, "sym_vec", self.query, 5)
        self.assertEqual([], self._streams, "a within-budget table must not stream")
        self.assertEqual(5, len(scored))
        self.assertEqual(1, len(search._VEC_CACHE))
        again = search._rank(self.con, "sym_vec", self.query, 5)
        self.assertEqual([rid for _, rid in scored], [rid for _, rid in again])

    def test_min_sim_filters_streamed_hits(self):
        """The relevance floor applies before the top-k cut, even while streaming."""
        config.VEC_CACHE_FLOATS = self.ROWS * self.DIM - 1
        scored = search._rank(self.con, "sym_vec", self.query, 5, min_sim=0.9999)
        self.assertEqual([1], [rid for _, rid in scored],
                         "only the exact match may clear the floor")

    def test_eviction_drops_the_least_recently_used(self):
        """The cache evicts the LRU variant, not the first one inserted."""
        config.VEC_CACHE_FLOATS = 10 ** 9
        config.VEC_CACHE_CAP = 2
        for upper in (150, 300):
            search._rank(self.con, "sym_vec", self.query, 3, "id <= ?", (upper,))
        # Re-querying the first variant makes the second one least recently used.
        search._rank(self.con, "sym_vec", self.query, 3, "id <= ?", (150,))
        search._rank(self.con, "sym_vec", self.query, 3, "id <= ?", (450,))
        self.assertEqual(2, len(search._VEC_CACHE))
        self.assertEqual({(150,), (450,)}, {k[3] for k in search._VEC_CACHE},
                         "the re-queried variant must survive eviction")


class ToolDescriptionTest(unittest.TestCase):
    """Tool descriptions state each tool's boundary (P1.2), so the schema alone
    tells an LLM which tool to reach for."""

    def test_descriptions_state_their_boundary(self):
        desc = {t["name"]: t["description"] for t in mcp_server.TOOLS}
        # code_search: symbols by name/behavior; exact text goes to text_search.
        self.assertIn("Not for exact literals", desc["code_search"])
        self.assertIn("use text_search", desc["code_search"])
        # code_search exposes the fast exact-token mode (P1.4).
        props = next(t for t in mcp_server.TOOLS
                     if t["name"] == "code_search")["inputSchema"]["properties"]
        self.assertIn("fast", props)
        # references: symbol-reference search over the index, not arbitrary text.
        self.assertIn("symbol-reference search", desc["references"])
        self.assertIn("not text search", desc["references"])
        # file_outline and project_map: indexed files only.
        self.assertIn("indexed file", desc["file_outline"])
        self.assertIn("may return no outline", desc["file_outline"])
        self.assertIn("Indexed files only", desc["project_map"])
        # index_stats: the freshness check before trusting symbol results.
        self.assertIn("check index freshness before trusting symbol results",
                      desc["index_stats"])
        # recall: one round trip for memory + code, but the two rankings stay
        # separate and exact-text work goes to text_search.
        self.assertIn("A fact never enters the code ranking", desc["recall"])
        self.assertIn("use text_search", desc["recall"])
        # decisions_for: the inversion query — governing decisions, not topic
        # search; general fact search goes to facts_search.
        self.assertIn("Not general fact search", desc["decisions_for"])
        self.assertIn("use facts_search", desc["decisions_for"])
        # review_brief: the composition tool — bounded, git-fed, and it neither
        # reads file contents nor searches behavior.
        self.assertIn("Bounded to 10 paths", desc["review_brief"])
        self.assertIn("diff parsing is not done", desc["review_brief"])
        self.assertIn("use file_read", desc["review_brief"])
        self.assertIn("use code_search", desc["review_brief"])


if __name__ == "__main__":
    unittest.main()
