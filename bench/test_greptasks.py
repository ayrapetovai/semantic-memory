r"""CI gate for the grep-equivalent task suite (P2.2).

Run: python -m pytest bench/test_greptasks.py -v (or python -m unittest bench.test_greptasks).

Like test_quality.py the fixtures are copied to a temporary directory: no test
writes into the repo. `python bench/greptasks.py` prints the human-readable
comparison report from the same harness; this gate asserts the regression
points: every task recalled by both sides at recall@k/MRR 1.0, no false
positives, the first call already carries the evidence (one tool call is
enough to answer), MCP output stays inside the token and latency budgets,
stale hits are flagged and live text shows the new content, and a crowded
name ranks the implementation above the test double.

The grep comparison runs whenever rg or GNU grep is on PATH. When neither is
installed the gate still guards the semantic-memory side alone.
"""

import os
import shutil
import sys
import tempfile
import unittest

BENCH = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(BENCH)
sys.path.insert(0, ROOT)

from bench import greptasks, score  # noqa: E402

TASK_RECALL = 1.0  # deterministic fixtures: every expected file must be in top-k
TASK_MRR = 1.0     # with zero false positives the first hit is always expected
TOKEN_P95 = 200    # ~chars/4; observed ~25, headroom for formatting changes
LATENCY_P95 = 2.0  # seconds; observed ~2 ms, headroom for slow CI runners


class GreptasksGateTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.mkdtemp(prefix="sm-greptasks-gate-")
        cls.results = greptasks.run_all(cls.tmp)

    @classmethod
    def tearDownClass(cls):
        shutil.rmtree(cls.tmp, ignore_errors=True)

    def _sides(self):
        """(name, rows) for every side that ran; grep is None without a tool."""
        yield "mcp", self.results["mcp"]
        if self.results["grep"] is not None:
            yield "grep", self.results["grep"]

    def test_every_task_recalled(self):
        for side, rows in self._sides():
            for row in rows:
                self.assertEqual(row["recall@k"], TASK_RECALL,
                                 "%s task %s: got %s, expected %s"
                                 % (side, row["q"], row["got"], row["expect"]))

    def test_summary_gates(self):
        for side, rows in self._sides():
            stats = score.summarize(rows, greptasks.TOP_K)
            self.assertGreaterEqual(stats["recall@k"], TASK_RECALL, side)
            self.assertGreaterEqual(stats["mrr"], TASK_MRR, side)

    def test_no_false_positives(self):
        for side, rows in self._sides():
            for row in rows:
                self.assertFalse(row["fp"], "%s task %s pulled in %s"
                                 % (side, row["q"], row["got"]))

    def test_first_call_carries_evidence(self):
        # workflow metric: answering a grep-equivalent task takes one tool call,
        # no follow-up symbol/file_read round-trip
        for side, rows in self._sides():
            self.assertTrue(all(row["first_call"] for row in rows), side)

    def test_token_budget(self):
        summary = greptasks.side_summary(self.results["mcp"])
        self.assertLessEqual(summary["token_p95"], TOKEN_P95)

    def test_latency(self):
        summary = greptasks.side_summary(self.results["mcp"])
        self.assertLess(summary["latency_p95_s"], LATENCY_P95)
        if self.results["grep"] is not None:
            grep_summary = greptasks.side_summary(self.results["grep"])
            self.assertLess(grep_summary["latency_p95_s"], LATENCY_P95)

    def test_stale_hits_flagged_and_text_live(self):
        stale = self.results["stale"]
        self.assertGreater(stale["hits"], 0, "the stale query found nothing at all")
        self.assertEqual(stale["unflagged"], 0)
        self.assertTrue(stale["flagged"])
        self.assertTrue(stale["text_live"], "text_search did not see the new content")
        if self.results["grep"] is not None:
            self.assertTrue(self.results["grep_live"])

    def test_crowding_ranks_implementation_first(self):
        crowding = self.results["crowding"]
        self.assertEqual(crowding["first_file"], self.results["crowding_expect"])


if __name__ == "__main__":
    unittest.main()