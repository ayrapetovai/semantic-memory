r"""Retrieval quality: nonsense queries and noisy topics must not be injected."""

import os
import sys
import tempfile
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

from semantic_memory import codeindex, config, db, embed, facts, search  # noqa: E402


class SearchQualityTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.mkdtemp()
        cls.old_memory = config.MEMORY_DIR
        config.MEMORY_DIR = os.path.join(cls.tmp, "memory")
        os.makedirs(config.MEMORY_DIR)
        with open(os.path.join(config.MEMORY_DIR, "plugin.md"), "w", encoding="utf-8") as f:
            f.write("# plugin\n\n## Decision stream\n\n"
                    "- Plugin delivery uses init.py --plugin.\n"
                    "- (2026-01-01) Hybrid ranking merges FTS and vector results.\n")
        with open(os.path.join(config.MEMORY_DIR, "chat.md"), "w", encoding="utf-8") as f:
            f.write("# chat\n\n## Decision stream\n\n"
                    "- Where do I install the plugin?\n- ok.\n")
        cls.con = db.connect(os.path.join(cls.tmp, "index.db"))
        facts.rebuild_facts(cls.con)

    @classmethod
    def tearDownClass(cls):
        config.MEMORY_DIR = cls.old_memory
        cls.con.close()

    def test_nonsense_query_returns_nothing(self):
        if embed.available():
            self.assertEqual([], search.search_facts(self.con, "asdkjhasd qwerty", k=5))
            self.assertEqual([], search.search_facts(self.con, "zzzqqqxxxyyy plugh", k=5))
        # the floor is configurable: a strict floor still leaves FTS hits
        self.assertTrue(search.search_facts(self.con, "hybrid ranking", k=5,
                                            min_sim=0.99))

    def test_exclude_topics_removes_prompt_noise(self):
        all_hits = search.search_facts(self.con, "install plugin", k=10)
        self.assertTrue(any(h["topic"] == "chat" for h in all_hits))
        clean = search.search_facts(self.con, "install plugin", k=10,
                                    exclude_topics=["chat"])
        self.assertTrue(clean)
        self.assertNotIn("chat", [h["topic"] for h in clean])

    def test_result_has_provenance_and_date(self):
        hits = search.search_facts(self.con, "hybrid ranking", k=3)
        self.assertTrue(hits)
        self.assertIn("via", hits[0])
        self.assertIn(hits[0]["via"], ("fts", "vec", "both"))
        self.assertEqual("2026-01-01", hits[0]["added"])


class SymbolFloorTest(unittest.TestCase):
    r"""Symbol search must not hand the model weak vector hits."""

    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.mkdtemp()
        with open(os.path.join(cls.tmp, "engine.py"), "w", encoding="utf-8") as f:
            f.write('def merge_ranks(ranks, window=60):\n'
                    '    """Fuse FTS and vector rankings into one sorted list."""\n'
                    '    scores = {}\n'
                    '    for lst in ranks:\n'
                    '        for rank, rid in enumerate(lst, start=1):\n'
                    '            scores[rid] = scores.get(rid, 0.0) + 1.0 / (window + rank)\n'
                    '    return sorted(scores)\n')
        cls.con = db.connect(os.path.join(cls.tmp, "index.db"))
        codeindex.index_root(cls.con, cls.tmp)

    @classmethod
    def tearDownClass(cls):
        cls.con.close()

    def test_nonsense_query_returns_nothing(self):
        # without vectors the floor never runs, so an empty result proves nothing
        if not embed.available():
            self.skipTest("embeddings unavailable")
        self.assertEqual([], search.search_symbols(
            self.con, "zzzqqqxxxyyy mxyzptk plugh", k=5))

    def test_meaning_query_reports_provenance(self):
        if not embed.available():
            self.skipTest("embeddings unavailable")
        hits = search.search_symbols(self.con, "fuse rankings into one sorted list", k=5)
        self.assertTrue(hits)
        self.assertEqual("merge_ranks", hits[0]["qual"])
        # the meaning branch must be what found it, not the token branch
        self.assertNotEqual("fts", hits[0]["via"])
        self.assertGreaterEqual(hits[0]["sim"], config.MIN_VECTOR_SIM)

    def test_strict_floor_keeps_exact_token_hits(self):
        if not embed.available():
            self.skipTest("embeddings unavailable")
        hits = search.search_symbols(self.con, "merge_ranks", k=5, min_sim=0.99)
        self.assertTrue(hits)
        self.assertEqual("merge_ranks", hits[0]["qual"])
        self.assertEqual("fts", hits[0]["via"])
        self.assertIsNone(hits[0]["sim"])

    def test_min_sim_reaches_symbol_search(self):
        """A raised floor must filter the vector branch, not be ignored."""
        if not embed.available():
            self.skipTest("embeddings unavailable")
        default = search.search_symbols(self.con, "merge_ranks", k=5)
        self.assertEqual("both", default[0]["via"])
        strict = search.search_symbols(self.con, "merge_ranks", k=5, min_sim=0.95)
        self.assertTrue(strict)
        self.assertEqual("fts", strict[0]["via"])
        self.assertIsNone(strict[0]["sim"])


if __name__ == "__main__":
    unittest.main()
