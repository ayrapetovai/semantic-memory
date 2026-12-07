r"""Offline retrieval quality gates. Run: python -m pytest bench/test_quality.py -v.

The fixtures are copied to a temporary directory: no test writes into the repo.
The first call warms the embedding model; latency is measured afterwards.
"""

import json
import os
import shutil
import sys
import tempfile
import time
import unittest

BENCH = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(BENCH)
sys.path.insert(0, ROOT)

from semantic_memory import codeindex, config, db, embed, facts, search  # noqa: E402
from bench import score  # noqa: E402

CODE_RECALL = 0.85
CODE_MRR = 0.60
FACTS_PRECISION = 0.80
DECISIONS_PRECISION = 0.80  # P4.2: decisions_for gate, same floor as facts
LATENCY_P95 = 0.20  # seconds, warm recall on the small fixture
VECTOR_SYMBOLS = 8000
STRONG_LATENCY = 0.25      # seconds: an exact query must not scan the vectors
PARAPHRASE_LATENCY = 5.0   # seconds: generous bound for the one-off scan


def load_queries():
    with open(os.path.join(BENCH, "queries.json"), encoding="utf-8") as f:
        return json.load(f)


class QualityTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.mkdtemp(prefix="sm-bench-")
        cls.old_memory = config.MEMORY_DIR
        cls.memory = os.path.join(cls.tmp, "memory")
        cls.code_root = os.path.join(cls.tmp, "code_root")
        shutil.copytree(os.path.join(BENCH, "fixtures", "facts_topics"), cls.memory)
        shutil.copytree(os.path.join(BENCH, "fixtures", "code_root"), cls.code_root)
        config.MEMORY_DIR = cls.memory
        cls.con = db.connect(os.path.join(cls.tmp, "index.db"))
        facts.rebuild_facts(cls.con)
        codeindex.index_root(cls.con, cls.code_root)
        cls.queries = load_queries()

    @classmethod
    def tearDownClass(cls):
        config.MEMORY_DIR = cls.old_memory
        cls.con.close()
        shutil.rmtree(cls.tmp, ignore_errors=True)

    def code_rows(self):
        rows = []
        for case in self.queries["code"]:
            got = ["%s:%s" % (h["file"], h["qual"])
                   for h in search.search_symbols(self.con, case["q"], case["k"])]
            rows.append({"q": case["q"], "expect": case["expect"], "got": got})
        return rows

    def fact_rows(self, group="facts"):
        rows = []
        for case in self.queries[group]:
            got = ["%s:%d" % (h["topic"], h["num"])
                   for h in search.search_facts(
                       self.con, case["q"], case["k"],
                       exclude_topics=case.get("excludeTopics"))]
            rows.append({"q": case["q"], "expect": case["expect"], "got": got})
        return rows

    def test_code_recall_and_mrr(self):
        rows = self.code_rows()
        stats = score.summarize(rows, 5)
        print("code:", stats)
        self.assertGreaterEqual(stats["recall@k"], CODE_RECALL, stats)
        self.assertGreaterEqual(stats["mrr"], CODE_MRR, stats)

    def test_facts_precision(self):
        rows = self.fact_rows()
        stats = score.summarize(rows, 5)
        print("facts:", stats)
        self.assertGreaterEqual(stats["precision@k"], FACTS_PRECISION, stats)

    def test_decisions_for_gate(self):
        # P4.2: the compliance query on the same fixture — known governing
        # facts per file/symbol, plus a dead-path trap that must govern
        # nothing (the superseded governance bullet is never indexed).
        rows = []
        for case in self.queries["decisions"]:
            view = search.decisions_for(self.con, path=case.get("path"),
                                        symbol=case.get("symbol"), k=case["k"])
            got = ["%s:%d" % (h["topic"], h["num"]) for h in view["hits"]]
            rows.append({"q": case.get("path") or case["symbol"],
                         "expect": case["expect"], "got": got})
        stats = score.summarize(rows, 5)
        print("decisions:", stats)
        self.assertGreaterEqual(stats["recall@k"], DECISIONS_PRECISION, stats)
        self.assertGreaterEqual(stats["precision@k"], DECISIONS_PRECISION, stats)

    def test_nonsense_injects_nothing(self):
        for row in self.fact_rows("nonsense"):
            self.assertEqual([], row["got"], row)

    def test_chat_is_excluded(self):
        for row in self.fact_rows("chat_excluded"):
            self.assertFalse(any(g.startswith("chat:") for g in row["got"]), row)

    def test_warm_recall_latency(self):
        query = "hybrid ranking reciprocal rank fusion"
        search.search_facts(self.con, query, 5)  # warm the model and the cache
        times = []
        for _ in range(20):
            start = time.perf_counter()
            search.search_facts(self.con, query, 5)
            times.append(time.perf_counter() - start)
        measured = score.p95(times)
        print("recall p95: %.4fs" % measured)
        self.assertLess(measured, LATENCY_P95, "p95 %.4fs" % measured)


class VectorCostTest(unittest.TestCase):
    """P1.4 scale check on a synthetic index (random vectors, no model training).

    An exact query must be answered without touching sym_vec at all — its cost
    stops growing with the index size — while a paraphrase query must still
    fall back to the vector scan. `_vec` is wrapped with a call counter, so the
    branch decision is asserted directly, not inferred from timings alone.
    """

    @classmethod
    def setUpClass(cls):
        probe = embed.embed(["probe for the embedding dimension"])
        if not probe:
            raise unittest.SkipTest("embedding model unavailable")
        cls.dim = len(probe[0])
        cls.tmp = tempfile.mkdtemp(prefix="sm-vec-cost-")
        cls.con = db.connect(os.path.join(cls.tmp, "index.db"))
        cls._build()
        cls.vec_calls = []
        cls._real_vec = search._vec

        def counting_vec(*args, **kwargs):
            cls.vec_calls.append(args)
            return cls._real_vec(*args, **kwargs)

        search._vec = counting_vec

    @classmethod
    def tearDownClass(cls):
        search._vec = cls._real_vec
        search.clear_vector_cache()
        cls.con.close()
        shutil.rmtree(cls.tmp, ignore_errors=True)

    @classmethod
    def _build(cls):
        import random
        rng = random.Random(42)
        for i in range(VECTOR_SYMBOLS):
            name = "synthetic_fn_%04d" % i
            text = ("%s def synthetic_fn(): batch processing handler\n"
                    "build rows for the cache" % name)
            rid = i + 1
            cls.con.execute(
                "INSERT INTO sym (id, file, name, qual, kind, start, end, sig, doc,"
                " body) VALUES (?, ?, ?, ?, 'function', 1, 3, ?, ?, ?)",
                (rid, "synthetic.py", name, name, "def synthetic_fn():",
                 "batch processing handler", text))
            cls.con.execute("INSERT INTO sym_fts (rowid, text, file, lang)"
                            " VALUES (?, ?, ?, 'python')", (rid, text, "synthetic.py"))
            cls.con.execute("INSERT INTO sym_vec (id, emb) VALUES (?, ?)",
                            (rid, embed.pack([rng.random() for _ in range(cls.dim)])))
        cls.con.commit()

    def setUp(self):
        self.vec_calls.clear()

    def test_1_strong_exact_query_never_scans(self):
        start = time.perf_counter()
        hits = search.search_symbols(self.con, "batch processing handler", k=8)
        elapsed = time.perf_counter() - start
        self.assertEqual(self.vec_calls, [], "an exact query must not touch the vectors")
        self.assertEqual(len(hits), 8)
        self.assertTrue(all(h["via"] == "fts" for h in hits))
        print("exact query on %d vectors: %.4fs (no scan)" % (VECTOR_SYMBOLS, elapsed))
        self.assertLess(elapsed, STRONG_LATENCY, "exact query took %.3fs" % elapsed)

    def test_2_paraphrase_query_still_scans(self):
        start = time.perf_counter()
        search.search_symbols(self.con, "zzzqqqxxxyyy", k=8)
        elapsed = time.perf_counter() - start
        self.assertEqual(len(self.vec_calls), 1, "weak queries must fall back to vectors")
        print("paraphrase query on %d vectors: %.4fs (scan)" % (VECTOR_SYMBOLS, elapsed))
        self.assertLess(elapsed, PARAPHRASE_LATENCY, "vector scan took %.3fs" % elapsed)

    def test_3_over_budget_table_streams_in_bounded_chunks(self):
        """P2.3: an over-budget table streams through a bounded top-k, never stacks.

        The cache budget is shrunk below the table size so this fixture behaves
        like a 200k-symbol index: the scan must go through `_stream_topk`, the
        matrix cache must stay empty, the answer must be identical to the cached
        scan's, and the query must stay inside the same latency bound. `min_sim`
        is lowered so the random fixture vectors actually clear the floor and
        the vector branch fills the answer.
        """
        query = "zzzqqqxxxyyy"
        search.clear_vector_cache()
        reference = ["%s:%s" % (h["file"], h["qual"])
                     for h in search.search_symbols(self.con, query, k=8, min_sim=-1.0)]
        self.assertEqual(8, len(reference), "the cached scan must fill the answer")
        old_budget = config.VEC_CACHE_FLOATS
        config.VEC_CACHE_FLOATS = VECTOR_SYMBOLS * 10  # ≪ 8000 × dim floats
        search.clear_vector_cache()
        streams = []
        real_stream = search._stream_topk

        def counting_stream(*args, **kwargs):
            streams.append(args)
            return real_stream(*args, **kwargs)

        search._stream_topk = counting_stream
        try:
            start = time.perf_counter()
            streamed = ["%s:%s" % (h["file"], h["qual"])
                        for h in search.search_symbols(self.con, query, k=8,
                                                       min_sim=-1.0)]
            elapsed = time.perf_counter() - start
        finally:
            search._stream_topk = real_stream
            config.VEC_CACHE_FLOATS = old_budget
            search.clear_vector_cache()
        self.assertEqual(1, len(streams), "an over-budget table must stream")
        self.assertEqual(0, len(search._VEC_CACHE),
                         "streaming must not populate the matrix cache")
        self.assertEqual(reference, streamed, "streaming must rank like the cached scan")
        print("streamed scan of %d vectors: %.4fs" % (VECTOR_SYMBOLS, elapsed))
        self.assertLess(elapsed, PARAPHRASE_LATENCY, "streamed scan took %.3fs" % elapsed)


if __name__ == "__main__":
    unittest.main()
