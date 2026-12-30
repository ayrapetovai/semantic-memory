r"""dupes: cross-file copy-paste detection (same name, similar body).

The gate is the point: a shared name alone must not report a pair, only a shared
name AND a similar body does. These fixtures pin both halves — an identical
cross-file copy is found, a same-named-but-different function is not — plus the
scope filter that keeps test boilerplate out of the default view.
"""

import json
import os
import shutil
import sys
import tempfile
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

import embedstub  # noqa: E402

embedstub.install()

from semantic_memory import codeindex, config, db, mcp_server, search  # noqa: E402

SUM = '''"""Sum every number, doubled."""
    total = 0
    for item in value:
        total += item * 2
    return total'''

FILES = {
    "src/alpha.py": '"""Alpha."""\n\n\ndef helper(value):\n    %s\n' % SUM,
    "src/beta.py": '"""Beta."""\n\n\ndef helper(value):\n    %s\n' % SUM,
    "src/gamma.py": ('"""Gamma."""\n\n\ndef helper(value):\n'
                     '    """Return the items joined by a dash."""\n'
                     '    return "-".join(value)\n'),
    "tests/test_alpha_copy.py": '"""Copy of alpha."""\n\n\ndef helper(value):\n    %s\n' % SUM,
    "tests/test_beta_copy.py": '"""Copy of beta."""\n\n\ndef helper(value):\n    %s\n' % SUM,
}


class DupesTest(unittest.TestCase):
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
        codeindex.index_root(self.con, self.root)

    def tearDown(self):
        self.con.close()
        os.chdir(self.cwd)
        shutil.rmtree(self.root, ignore_errors=True)

    def dupes(self, **kw):
        return search.find_dupes(self.con, **kw)

    def test_identical_cross_file_pair_is_found(self):
        res = self.dupes(scope="source")
        self.assertEqual(1, res["total"])
        pair = res["pairs"][0]
        self.assertEqual("helper", pair["name"])
        self.assertGreaterEqual(pair["sim"], config.CODE_DUPE_SIM)
        self.assertEqual({"src/alpha.py", "src/beta.py"},
                         {pair["a"]["file"], pair["b"]["file"]})

    def test_same_name_different_logic_is_not_reported(self):
        res = self.dupes(scope="source")
        files = set()
        for pair in res["pairs"]:
            files.add(pair["a"]["file"])
            files.add(pair["b"]["file"])
        self.assertNotIn("src/gamma.py", files)

    def test_scope_source_excludes_test_pairs(self):
        res = self.dupes(scope="source")
        for pair in res["pairs"]:
            self.assertFalse(config.is_test_path(pair["a"]["file"]))
            self.assertFalse(config.is_test_path(pair["b"]["file"]))

    def test_scope_tests_finds_test_pairs(self):
        res = self.dupes(scope="tests")
        self.assertTrue(res["pairs"])
        found = False
        for pair in res["pairs"]:
            self.assertTrue(config.is_test_path(pair["a"]["file"]))
            self.assertTrue(config.is_test_path(pair["b"]["file"]))
            if {pair["a"]["file"], pair["b"]["file"]} == {
                    "tests/test_alpha_copy.py", "tests/test_beta_copy.py"}:
                found = True
        self.assertTrue(found)

    def test_scope_all_includes_source_and_test_pairs(self):
        res = self.dupes(scope="all")
        file_sets = [{p["a"]["file"], p["b"]["file"]} for p in res["pairs"]]
        self.assertIn({"src/alpha.py", "src/beta.py"}, file_sets)
        self.assertIn({"tests/test_alpha_copy.py", "tests/test_beta_copy.py"},
                      file_sets)

    def test_path_filter_restricts_results(self):
        res = self.dupes(scope="all", path_filter="src/")
        self.assertTrue(res["pairs"])
        for pair in res["pairs"]:
            self.assertTrue(pair["a"]["file"].startswith("src/"))
            self.assertTrue(pair["b"]["file"].startswith("src/"))

    def test_invalid_scope_rejected(self):
        with self.assertRaises(ValueError):
            self.dupes(scope="bogus")

    def test_dupe_sim_unit(self):
        a = search._dupe_normalize("def f(x):\n    return x + 1\n")
        b = search._dupe_normalize("def f(x):\n    return x + 1\n")
        self.assertAlmostEqual(1.0, search._dupe_sim(a, b, 0.0))
        c = search._dupe_normalize(
            "def f(x):\n    result = []\n    for i in range(100):\n"
            "        result.append(i * i)\n    return result\n")
        self.assertLess(search._dupe_sim(a, c, 0.0), 0.6)

    def test_mcp_tool_renders_pair(self):
        """The MCP surface renders the same pair the CLI prints."""
        out = mcp_server.call_tool(self.con, "code_dupes", {"scope": "source"})
        self.assertIn("Dupes: 1 pair(s)", out)
        self.assertIn("helper", out)
        self.assertIn("src/alpha.py", out)
        self.assertIn("src/beta.py", out)

    def test_mcp_tool_json_format(self):
        """format json returns the engine result the text is rendered from."""
        data = json.loads(mcp_server.call_tool(
            self.con, "code_dupes", {"scope": "source", "format": "json"}))
        self.assertEqual(1, data["total"])
        self.assertEqual(1, len(data["pairs"]))
        self.assertEqual("helper", data["pairs"][0]["name"])
        self.assertEqual(config.CODE_DUPE_SIM, data["threshold"])
        self.assertEqual("source", data["scope"])

    def test_mcp_tool_empty_returns_message(self):
        """No matching pair is a message, not an error (path matches nothing)."""
        out = mcp_server.call_tool(
            self.con, "code_dupes", {"scope": "source", "path": "zzz"})
        self.assertIn("No same-name symbol pair", out)

    def test_mcp_tool_invalid_scope_is_message(self):
        """A bad scope is validated in the handler, not raised."""
        out = mcp_server.call_tool(self.con, "code_dupes", {"scope": "bogus"})
        self.assertIn("scope must be one of", out)

    def test_mcp_tool_k_truncates_and_notes(self):
        """k caps the pairs; the remainder is noted (scope all has several)."""
        out = mcp_server.call_tool(
            self.con, "code_dupes", {"scope": "all", "k": 1})
        self.assertIn("more; raise k", out)


if __name__ == "__main__":
    unittest.main()