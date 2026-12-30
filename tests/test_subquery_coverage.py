r"""P7.2: F5 per-subquestion coverage — split heuristic + round-robin interleave.

Two layers are pinned:

* `split_subqueries` — the conservative marker split: explicit markers only,
  every clause must carry real content (>= 2 tokens after stopword filtering),
  cap 3, ties prefer the longer marker. Single-clause and OOV questions never
  split, so the split cannot manufacture evidence.
* `search_facts` coverage — a compound question whose halves rank
  independently; the interleave must keep each subquestion's best inside the
  caller's k (the F5 miss: the "why" half's answer slid below the default k on
  the single shared ranking), deduped, output capped at k.

The search-level tests run with `useEmbed=False`: the interleave must not
require vectors (the no-embeddings fallback gate), and token-count ranking is
deterministic without the model.
"""

import os
import sys
import tempfile
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

import embedstub  # noqa: E402

embedstub.install()

from semantic_memory import db, search  # noqa: E402

# Corpus for the search-level tests. F5-F8 all carry the "who calls recall"
# half; id 1 carries the "why the floor stays" half; id 9 is noise for a
# third subquestion; ids 7-9 exist for the dedupe test. _fts_count breaks
# ties by rid descending, so the floor fact keeps the lowest rid: on the
# single shared ranking it sits below the fillers — the F5 miss — while its
# own subquestion still ranks it first.
FACTS = [
    (1, "beta", 8, "the floor stays at 0.45"),
    (5, "alpha", 1, "recall handler calls search_facts"),
    (6, "alpha", 2, "recall handler calls search_symbols"),
    (7, "alpha", 3, "recall handler calls the recall bridge"),
    (8, "alpha", 4, "recall handler calls recall batches"),
    (9, "gamma", 1, "unrelated filler about vector norms"),
    (10, "delta", 1, "recall floors and ceilings keep the index honest"),
    (11, "delta", 2, "recall ceilings cap the batch"),
    (12, "delta", 3, "recall floors keep the index honest"),
]

COMPOUND = "who calls recall, and why the floor stays"
THREE_WAY = "who calls recall, and why the floor stays, and what vector norms mean"


class SplitSubqueriesTest(unittest.TestCase):
    def test_compound_and_marker(self):
        q = "Who calls search_facts, and why did we keep the relevance floors?"
        self.assertEqual(search.split_subqueries(q),
                         ["Who calls search_facts",
                          "why did we keep the relevance floors?"])

    def test_each_marker_splits(self):
        for marker in (", and ", " and ", "; ", ", "):
            q = "recall floors" + marker + "relevance ceilings"
            self.assertEqual(search.split_subqueries(q),
                             ["recall floors", "relevance ceilings"], marker)

    def test_tie_prefers_longer_marker(self):
        # ", " and ", and " start at the same offset: the split must be
        # "recall floors" / "relevance ceilings", never "… , and" / "relevance…".
        q = "recall floors, and relevance ceilings"
        self.assertEqual(search.split_subqueries(q),
                         ["recall floors", "relevance ceilings"])

    def test_single_clause_untouched(self):
        q = "secret redaction before write"
        self.assertEqual(search.split_subqueries(q), [q])

    def test_cap_three_and_remainder_keeps_markers(self):
        q = "recall floors and relevance ceilings and vector norms and batch budgets"
        clauses = search.split_subqueries(q)
        self.assertEqual(clauses, ["recall floors", "relevance ceilings",
                                   "vector norms and batch budgets"])

    def test_thin_clause_blocks_split(self):
        # The second clause carries one content token ("why" is a stopword):
        # no split, the query stays whole.
        q = "who calls search_facts, and why"
        self.assertEqual(search.split_subqueries(q), [q])

    def test_stopword_only_clause_blocks_split(self):
        q = "recall floors, and the"
        self.assertEqual(search.split_subqueries(q), [q])

    def test_single_char_tokens_block_split(self):
        q = "a, b"  # query_tokens drops len-1 tokens: no content in either clause
        self.assertEqual(search.split_subqueries(q), [q])

    def test_oov_compound_still_splits_but_ranks_nothing(self):
        # The split itself is lexical; the OOV guard lives in the ranking
        # (pinned in CoverageTest). Splitting an OOV question is fine — its
        # halves simply rank nothing.
        q = ("when is the flamingo carousel migrating, "
             "and why does the penguin summit matter")
        self.assertEqual(len(search.split_subqueries(q)), 2)


class CoverageTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.con = db.connect(os.path.join(self.tmp, "index.db"))
        for rid, topic, num, text in FACTS:
            self.con.execute(
                "INSERT INTO fact (id, topic, num, text, added, superseded)"
                " VALUES (?, ?, ?, ?, NULL, NULL)", (rid, topic, num, text))
            self.con.execute(
                "INSERT INTO fact_fts (rowid, text, topic) VALUES (?, ?, ?)",
                (rid, text, topic))
        self.con.commit()

    def ids(self, hits):
        return [h["id"] for h in hits]

    def test_f5_coverage_interleave(self):
        # The F5 miss, pinned both ways: on the single shared ranking the
        # "why" half's answer (id 1) sits below the fillers — outside k=2. The
        # compound path must keep it inside via round-robin coverage.
        single = search._rank_facts(self.con, COMPOUND, 2, None, False, None, None)
        self.assertNotIn(1, self.ids(single))
        covered = search.search_facts(self.con, COMPOUND, 2, use_embed=False)
        self.assertEqual(self.ids(covered), [8, 1])  # A's best, then B's best
        self.assertEqual(len(covered), 2)  # output size never grows past k

    def test_three_way_coverage_at_k_equals_subqueries(self):
        hits = search.search_facts(self.con, THREE_WAY, 3, use_embed=False)
        self.assertEqual(set(self.ids(hits)), {8, 1, 9})  # one best per subquestion

    def test_k_cap_truncates_subqueries(self):
        for k in (1, 2):
            hits = search.search_facts(self.con, THREE_WAY, k, use_embed=False)
            self.assertLessEqual(len(hits), k)
            self.assertTrue(hits)

    def test_dedupe_across_subqueries(self):
        # id 10 ranks inside both halves ("recall floors" / "recall ceilings");
        # it must appear exactly once, and the output stays capped at k.
        hits = search.search_facts(self.con, "recall floors and recall ceilings", 4, use_embed=False)
        ids = self.ids(hits)
        self.assertEqual(len(ids), len(set(ids)))
        self.assertIn(10, ids)
        self.assertLessEqual(len(hits), 4)

    def test_oov_compound_behaves_like_its_halves(self):
        # T10's guard on a compound question: the split arms, but neither half
        # ranks anything, so the compound returns the same empty result.
        q = ("when is the flamingo carousel migrating, "
             "and why does the penguin summit matter")
        half1, half2 = search.split_subqueries(q)
        self.assertEqual(search.search_facts(self.con, q, use_embed=False), [])
        self.assertEqual(search.search_facts(self.con, half1, use_embed=False), [])
        self.assertEqual(search.search_facts(self.con, half2, use_embed=False), [])

    def test_thin_clause_query_takes_single_path(self):
        # "… , and why" carries one content token in the second clause: no
        # split, and the result is exactly the single-ranking one.
        q = "who calls recall, and why"
        self.assertEqual(search.split_subqueries(q), [q])
        hits = search.search_facts(self.con, q, 5, use_embed=False)
        self.assertEqual(self.ids(hits), self.ids(
            search._rank_facts(self.con, q, 5, None, False, None, None)))
        self.assertNotIn(1, self.ids(hits))  # the floor fact stays out

    def test_single_clause_query_unchanged(self):
        q = "who calls recall"
        hits = search.search_facts(self.con, q, 5, use_embed=False)
        self.assertEqual(self.ids(hits), self.ids(
            search._rank_facts(self.con, q, 5, None, False, None, None)))
        self.assertEqual(self.ids(hits), [8, 7, 6, 5, 12])


if __name__ == "__main__":
    unittest.main()