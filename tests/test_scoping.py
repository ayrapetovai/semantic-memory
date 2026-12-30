r"""code_search scoping: scope, glob/excludeGlob, ranking and dedupe."""

import os
import shutil
import sys
import tempfile
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

import embedstub  # noqa: E402

embedstub.install()

from semantic_memory import codeindex, config, db, embed, mcp_server, search  # noqa: E402

FILES = {
    "src/orders.py": '''"""Order processing."""


def process_order(order):
    """Process one order: validate it, charge it, ship it."""
    return charge(order)


def charge(order):
    """Charge one order."""
    return order


def process_order_batch(orders):
    """Process many orders."""
    return [process_order(o) for o in orders]
''',
    "src/legacy.py": '''"""Legacy order code kept for old callers."""


def process_order(order):
    """Older copy of the order processing entry point."""
    return order
''',
    "tests/test_orders.py": '''"""Tests for order processing."""


def test_process_order():
    """Test the process_order implementation."""
    return True


def test_process_order_batch():
    """Test the batch variant."""
    return True
''',
    "bench/bench_orders.py": '''"""Benchmarks for order processing."""


def process_order_bench():
    """Benchmark process_order."""
    return 1
''',
    "src/util.js": '''export function formatOrder(order) {
  return String(order);
}
''',
}


class ScopingTest(unittest.TestCase):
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

    def search(self, query, **kw):
        kw.setdefault("use_embed", False)
        return search.search_symbols(self.con, query, kw.pop("k", 20), **kw)

    def test_test_path_detection(self):
        for rel in ("tests/test_a.py", "src/tests/x.py", "test_a.py",
                    "a_test.go", "foo.test.js", "spec/x.ts", "bench/x.py",
                    "conftest.py", "Foo.Tests/Bar.cs", "a/b/BarTests.cs"):
            self.assertTrue(config.is_test_path(rel), rel)
        for rel in ("src/orders.py", "latest_notes.py", "src/testing.py",
                    "contest/x.py", "src/spec_helper.py", "src/legacy.py"):
            self.assertFalse(config.is_test_path(rel), rel)

    def test_default_ranking_deprioritizes_tests(self):
        """A production query is not answered by test helpers: test/bench hits
        stay visible, but every source hit ranks above them."""
        hits = self.search("process order")
        files = [h["file"] for h in hits]
        self.assertIn("src/orders.py", files)
        self.assertIn("tests/test_orders.py", files)
        self.assertIn("bench/bench_orders.py", files)
        source_at = [i for i, h in enumerate(hits) if not config.is_test_path(h["file"])]
        test_at = [i for i, h in enumerate(hits) if config.is_test_path(h["file"])]
        self.assertTrue(source_at and test_at)
        self.assertLess(max(source_at), min(test_at))
        self.assertFalse(config.is_test_path(hits[0]["file"]))

    def test_scope_tests_searches_tests_intentionally(self):
        hits = self.search("process order", scope="tests")
        self.assertTrue(hits)
        for h in hits:
            self.assertTrue(config.is_test_path(h["file"]), h["file"])
        self.assertIn("tests/test_orders.py", [h["file"] for h in hits])

    def test_scope_source_excludes_tests(self):
        hits = self.search("process order", scope="source")
        self.assertTrue(hits)
        for h in hits:
            self.assertFalse(config.is_test_path(h["file"]), h["file"])
        self.assertIn("src/orders.py", [h["file"] for h in hits])

    def test_glob_filters_are_predictable(self):
        hits = self.search("process order", glob="src/**/*.py")
        self.assertTrue(hits)
        for h in hits:
            self.assertTrue(h["file"].startswith("src/")
                            and h["file"].endswith(".py"), h["file"])
        # A basename glob matches at any depth, like text_search.
        hits = self.search("process order", glob="*.py")
        self.assertIn("tests/test_orders.py", [h["file"] for h in hits])
        # Exclusion removes matches; it also wins over inclusion.
        hits = self.search("process order", exclude_glob="tests/**")
        self.assertNotIn("tests/test_orders.py", [h["file"] for h in hits])
        hits = self.search("process order", glob="**/*.py",
                           exclude_glob="tests/**")
        self.assertTrue(hits)
        for h in hits:
            self.assertFalse(h["file"].startswith("tests/"), h["file"])
        # A glob without matches returns an empty list, not an error.
        self.assertEqual([], self.search("process order", glob="no/such/**"))

    def test_dedupe_collapses_same_names(self):
        hits = self.search("process order")
        names = [h["qual"].rsplit(".", 1)[-1] for h in hits]
        self.assertEqual(len(names), len(set(names)))
        self.assertEqual(1, names.count("process_order"))
        raw = self.search("process order", dedupe=False)
        raw_names = [h["qual"].rsplit(".", 1)[-1] for h in raw]
        self.assertGreaterEqual(raw_names.count("process_order"), 2)

    def test_scope_validation_rejects_unknown_values(self):
        text = mcp_server.call_tool(self.con, "code_search",
                                    {"query": "process order", "scope": "bogus"})
        self.assertIn("scope must be one of", text)

    def test_scope_filter_applies_to_vector_branch(self):
        if not embed.available():
            self.skipTest("fastembed is not installed")
        hits = search.search_symbols(self.con, "order processing", 10,
                                     use_embed=True, scope="source")
        self.assertTrue(hits)
        for h in hits:
            self.assertFalse(config.is_test_path(h["file"]), h["file"])


if __name__ == "__main__":
    unittest.main()