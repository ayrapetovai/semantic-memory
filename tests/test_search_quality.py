r"""Retrieval quality: nonsense queries and noisy topics must not be injected."""

import os
import sys
import tempfile
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

import embedstub  # noqa: E402

embedstub.install()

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

    def test_natural_language_nonsense_injects_nothing(self):
        """P3.1: stopwords must not dress an OOV question up as evidence.

        The gibberish queries above have no stopwords in the corpus; a real
        question ("is"/"the"/"to" matching everything) used to come back with
        ~0.015-score hits instead of this empty result.
        """
        q = "When is the flamingo carousel migrating to staging?"
        # no fixture fact contains any content token of the query
        self.assertEqual([], search.search_facts(self.con, q, k=5, use_embed=False))
        if embed.available():
            # the vector branch alone cannot carry it: nothing shares a token,
            # so MIN_VECTOR_STRONG_SIM applies.
            self.assertEqual([], search.search_facts(self.con, q, k=5))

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


class StopwordFloorTest(unittest.TestCase):
    """P3.1: the lexical noise floor, pinned end to end.

    Stopword filtering in query_tokens is the shipped fix: an OOV question can
    no longer ride "is"/"the"/"to" into an answer. The stronger companion rule
    (FTS-only hits must share >=2 content tokens once the query carries >=4)
    was implemented, measured and dropped: exact-token FTS has no stemming, so
    prose questions share exactly one token form with their answer
    ("floors"/"floor") and the rule dropped legitimate hits. These tests pin
    both halves — noise returns nothing, and the single-shared-token cases the
    rule would have eaten still answer. use_embed=False keeps the FTS-side
    behavior deterministic in both environments.
    """

    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.mkdtemp()
        cls.old_memory = config.MEMORY_DIR
        config.MEMORY_DIR = os.path.join(cls.tmp, "memory")
        os.makedirs(config.MEMORY_DIR)
        with open(os.path.join(config.MEMORY_DIR, "measurement.md"), "w", encoding="utf-8") as f:
            f.write("# measurement\n\n## Decision stream\n\n"
                    "- (2026-12-02) Recall floor: keep `MIN_VECTOR_SIM` at 0.45 "
                    "and do not set a plugin `minSim` default.\n"
                    "- (2026-01-01) Hybrid ranking merges FTS and vector results.\n"
                    "- (2026-01-01) The code root is the process cwd and each "
                    "root has its own index file.\n")
        cls.con = db.connect(os.path.join(cls.tmp, "index.db"))
        facts.rebuild_facts(cls.con)

    @classmethod
    def tearDownClass(cls):
        config.MEMORY_DIR = cls.old_memory
        cls.con.close()

    def test_stopwords_are_filtered_and_fall_back(self):
        self.assertEqual(["load_config", "load", "config"],
                         search.query_tokens("load_config"))
        self.assertEqual(["vector", "cache"],
                         search.query_tokens("the vector cache"))
        # everything filtered -> the raw tokens are kept, so the query still
        # searches instead of silently becoming a different query
        self.assertEqual(["the", "is", "of"], search.query_tokens("the is of"))
        self.assertTrue(search.search_facts(self.con, "and do not", k=5,
                                            use_embed=False))

    def test_short_queries_are_unaffected(self):
        # one- and two-token queries behave exactly as before the floor
        hits = search.search_facts(self.con, "ranking", k=5, use_embed=False)
        self.assertTrue(any("Hybrid ranking" in h["text"] for h in hits))
        self.assertEqual([], search.search_facts(self.con, "zzzqqq plugh", k=5,
                                                 use_embed=False))

    def test_single_shared_content_token_still_answers(self):
        """The T9 regression, pinned: a natural question sharing exactly one
        content token with its fact ("floors" never matches "floor" in exact-
        token FTS) must still find it — at any query length."""
        for q in ("why keep relevance floors",
                  "Who calls search_facts, and why did we keep the relevance "
                  "floors?"):
            for use_embed in (True, False):
                hits = search.search_facts(self.con, q, k=5, use_embed=use_embed)
                self.assertTrue(hits, (q, use_embed))
                self.assertTrue(any("MIN_VECTOR_SIM" in h["text"] for h in hits),
                                (q, use_embed))

    def test_one_shared_token_paraphrase_still_answers(self):
        """The bench regression (Q-A shape): "memory directory follows cwd"
        shares only "cwd" with its fact and the vector floor cannot carry it;
        the dropped collision rule used to empty this answer."""
        hits = search.search_facts(self.con, "memory directory follows cwd",
                                   k=5, use_embed=False)
        self.assertTrue(hits)
        self.assertTrue(any("process cwd" in h["text"] for h in hits))

    def test_two_shared_content_tokens_are_kept(self):
        hits = search.search_facts(self.con, "how does vector ranking fusion work",
                                   k=5, use_embed=False)
        self.assertTrue(hits)
        self.assertIn("Hybrid ranking", hits[0]["text"])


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

    def test_natural_language_nonsense_injects_nothing(self):
        """P3.1 on the code side: stopwords are filtered before the FTS OR is
        built, so a question whose content words appear nowhere returns nothing
        instead of riding "and"/"the" into a hit. use_embed=False keeps it
        deterministic: only the token branch can answer, and without the
        filtering the shared "and" would match the docstring."""
        hits = search.search_symbols(
            self.con, "how does the flamingo carousel work and when is it migrating",
            k=5, use_embed=False)
        self.assertEqual([], hits)


if __name__ == "__main__":
    unittest.main()
