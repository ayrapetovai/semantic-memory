r"""CLI regression: options after the positional, lint and gc commands."""

import datetime
import os
import subprocess
import sys
import tempfile
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

import embedstub  # noqa: E402

embedstub.install()

from semantic_memory import embed  # noqa: E402


class CliTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        memory = os.path.join(self.tmp, "memory")
        os.makedirs(memory)
        with open(os.path.join(memory, "flow.md"), "w", encoding="utf-8") as f:
            f.write("# flow\n\n## Decision stream\n\n"
                    "- (%s) The code root is the process cwd.\n"
                    % datetime.date.today().isoformat())
        self.env = dict(os.environ)
        self.env.update({
            "PYTHONPATH": ROOT,
            "SEMANTIC_MEMORY_MEMORY_DIR": memory,
            "SEMANTIC_MEMORY_DB": os.path.join(self.tmp, "index.db"),
            "SEMANTIC_MEMORY_INDEX_DIR": os.path.join(self.tmp, "indexes"),
        })

    def run_cli(self, *args):
        return subprocess.run(
            [sys.executable, "-m", "semantic_memory.cli", *args],
            cwd=self.tmp, env=self.env, capture_output=True, text=True, timeout=120)

    def test_k_after_positional(self):
        result = self.run_cli("facts", "code root", "--k", "3")
        self.assertEqual(0, result.returncode, result.stderr)
        self.assertNotIn("unrecognized", result.stderr)
        self.assertIn("flow", result.stdout)

    def test_index_accepts_single_file(self):
        project = os.path.join(self.tmp, "project")
        os.makedirs(project, exist_ok=True)
        with open(os.path.join(project, "alpha.py"), "w", encoding="utf-8") as f:
            f.write("def alpha():\n    return 1\n")
        with open(os.path.join(project, "beta.py"), "w", encoding="utf-8") as f:
            f.write("def beta():\n    return 2\n")
        result = self.run_cli("index", "alpha.py", "--root", project)
        self.assertEqual(0, result.returncode, result.stderr)
        self.assertIn("rebuilt 1", result.stdout)
        found = self.run_cli("symbol", "alpha", "--root", project)
        self.assertEqual(0, found.returncode, found.stderr)
        self.assertIn("alpha", found.stdout)
        self.assertNotIn("[stale", found.stdout)
        missing = self.run_cli("symbol", "beta", "--root", project)
        self.assertEqual(1, missing.returncode)
        self.assertIn("beta.py", missing.stdout)

    def test_stats_reports_disk_freshness_and_deep(self):
        project = os.path.join(self.tmp, "project")
        os.makedirs(project, exist_ok=True)
        with open(os.path.join(project, "one.py"), "w", encoding="utf-8") as f:
            f.write("def one():\n    return 1\n")
        self.run_cli("index", "--root", project)

        result = self.run_cli("stats", "--root", project)
        self.assertEqual(0, result.returncode, result.stderr)
        self.assertIn("db: ", result.stdout)
        self.assertIn("freshness: 0 stale · 0 missing", result.stdout)
        self.assertIn("unindexed: not checked", result.stdout)

        with open(os.path.join(project, "two.py"), "w", encoding="utf-8") as f:
            f.write("def two():\n    return 2\n")
        deep = self.run_cli("stats", "--deep", "--root", project)
        self.assertEqual(0, deep.returncode, deep.stderr)
        self.assertIn("unindexed: 1 file(s)", deep.stdout)
        self.assertIn("two.py", deep.stdout)

        skipped = self.run_cli("stats", "--no-freshness", "--root", project)
        self.assertEqual(0, skipped.returncode, skipped.stderr)
        self.assertIn("freshness: not checked", skipped.stdout)

    def test_index_rejects_escaping_path(self):
        project = os.path.join(self.tmp, "project")
        os.makedirs(project, exist_ok=True)
        with open(os.path.join(self.tmp, "outside.py"), "w", encoding="utf-8") as f:
            f.write("def outside():\n    pass\n")
        result = self.run_cli("index", "../outside.py", "--root", project)
        self.assertEqual(1, result.returncode)
        self.assertIn("escapes", result.stdout)

    def test_index_without_positional_reports_removed_count(self):
        # The whole-root branch unpacks index_root's 4-tuple, where `removed`
        # is a list; formatting it with %d crashed the command after the write.
        project = os.path.join(self.tmp, "project")
        os.makedirs(project, exist_ok=True)
        for name in ("a.py", "b.py"):
            with open(os.path.join(project, name), "w", encoding="utf-8") as f:
                f.write("def %s():\n    pass\n" % name[:-1])
        result = self.run_cli("index", "--root", project)
        self.assertEqual(0, result.returncode, result.stderr)
        self.assertIn("removed 0", result.stdout)
        self.assertNotIn("Traceback", result.stderr)
        # the count must actually count: delete a file and re-index
        os.remove(os.path.join(project, "b.py"))
        gone = self.run_cli("index", "--root", project)
        self.assertEqual(0, gone.returncode, gone.stderr)
        self.assertIn("removed 1", gone.stdout)
        self.assertNotIn("removed 0", gone.stdout)
        self.assertNotIn("Traceback", gone.stderr)

    def test_code_min_sim_reaches_search(self):
        """`code` must forward --min-sim; ignoring it left the default floor in force."""
        if not embed.available():
            self.skipTest("embeddings unavailable")
        project = os.path.join(self.tmp, "project")
        os.makedirs(project)
        with open(os.path.join(project, "engine.py"), "w", encoding="utf-8") as f:
            f.write('def merge_ranks(ranks, window=60):\n'
                    '    """Fuse FTS and vector rankings into one sorted list."""\n'
                    '    scores = {}\n'
                    '    for lst in ranks:\n'
                    '        for rank, rid in enumerate(lst, start=1):\n'
                    '            scores[rid] = scores.get(rid, 0.0) + 1.0 + rank\n'
                    '    return scores\n')
        self.run_cli("index", "--root", project)
        loose = self.run_cli("code", "merge_ranks", "--root", project)
        strict = self.run_cli("code", "merge_ranks", "--root", project, "--min-sim", "0.95")
        self.assertIn("via=both", loose.stdout)
        self.assertIn("sim=", loose.stdout)
        # the exact token still survives a strict floor, but the vector branch is gone
        self.assertIn("merge_ranks", strict.stdout)
        self.assertIn("via=fts", strict.stdout)
        self.assertNotIn("sim=", strict.stdout)

    def test_no_embed_empty_message_blames_tokens_not_floor(self):
        """With --no-embed nothing was filtered, so the floor must not be blamed."""
        project = os.path.join(self.tmp, "project")
        os.makedirs(project, exist_ok=True)
        with open(os.path.join(project, "engine.py"), "w", encoding="utf-8") as f:
            f.write("def merge_ranks(ranks):\n    return sorted(ranks)\n")
        self.run_cli("index", "--root", project)
        result = self.run_cli("code", "zzzqqqxxxyyy", "--no-embed", "--root", project)
        self.assertEqual(0, result.returncode, result.stderr)
        self.assertIn("exact tokens", result.stdout)
        self.assertNotIn("relevance floor", result.stdout)

    def test_lint_and_gc_are_available(self):
        lint = self.run_cli("lint")
        self.assertEqual(0, lint.returncode, lint.stderr)
        self.assertIn("memory clean", lint.stdout)
        gc = self.run_cli("gc", "--dry-run")
        self.assertEqual(0, gc.returncode, gc.stderr)
        self.assertIn("gc:", gc.stdout)


    def test_topics_and_fact_listing(self):
        """CLI parity for the MCP topics_list and facts_list tools."""
        with open(os.path.join(self.tmp, "memory", "flow.md"), "w", encoding="utf-8") as f:
            f.write("# flow\n\n## Decision stream\n\n"
                    "- (2026-01-01) Keep the code root as the process cwd.\n"
                    "- (2026-01-02, superseded 2026-03-01) Chdir per project instead.\n"
                    "- Cache the embedding matrix per index generation.\n\n"
                    "## Archive\n\n- (2020-01-01) Bundle with pipenv.\n")
        with open(os.path.join(self.tmp, "memory", "plugin.md"), "w", encoding="utf-8") as f:
            f.write("# plugin\n\n## Decision stream\n\n- Bridge reloads memory.\n")

        topics = self.run_cli("topics")
        self.assertEqual(0, topics.returncode, topics.stderr)
        self.assertIn("flow (2 facts)", topics.stdout)
        self.assertIn("plugin (1 fact)", topics.stdout)

        listed = self.run_cli("facts", "--list")
        self.assertEqual(0, listed.returncode, listed.stderr)
        self.assertIn("#flow:1", listed.stdout)
        self.assertIn("#plugin:1", listed.stdout)
        self.assertNotIn("Chdir", listed.stdout)  # history is hidden by default
        self.assertIn("--archived", listed.stdout)

        history = self.run_cli("facts", "--list", "--archived")
        self.assertIn("#flow:archive1 [archived]", history.stdout)
        self.assertIn("[superseded 2026-03-01]", history.stdout)

        one = self.run_cli("facts", "--list", "-k", "1")
        self.assertIn("#flow:1", one.stdout)
        self.assertNotIn("#plugin:1", one.stdout)
        self.assertIn("2 more", one.stdout)

        miss = self.run_cli("facts", "zzzqqqxxxyyy")
        self.assertIn("Known topics: flow, plugin", miss.stdout)
        self.assertIn('facts_list(topics=["flow"])', miss.stdout)



    def test_recall_answers_where_and_why(self):
        """P2.4 CLI parity: recall prints both streams, each bounded."""
        project = os.path.join(self.tmp, "project")
        os.makedirs(project, exist_ok=True)
        with open(os.path.join(project, "engine.py"), "w", encoding="utf-8") as f:
            f.write("def merge_ranks(ranks):\n"
                    "    \"\"\"Fuse rankings.\"\"\"\n"
                    "    return sorted(ranks)\n")
        with open(os.path.join(self.tmp, "memory", "flow.md"), "w", encoding="utf-8") as f:
            f.write("# flow\n\n## Decision stream\n\n"
                    "- (2026-01-01) merge_ranks lives in engine.py.\n")
        self.run_cli("index", "--root", project)
        result = self.run_cli("recall", "merge_ranks", "--no-embed", "--root", project)
        self.assertEqual(0, result.returncode, result.stderr)
        self.assertIn("Facts:", result.stdout)
        self.assertIn("Code:", result.stdout)
        self.assertIn("#flow:1", result.stdout)
        self.assertIn("merge_ranks", result.stdout)
        self.assertIn("links: engine.py", result.stdout)

        miss = self.run_cli("recall", "zzzqqqxxxyyy", "--no-embed", "--root", project)
        self.assertEqual(0, miss.returncode, miss.stderr)
        self.assertIn("none", miss.stdout)
        self.assertIn("text_search", miss.stdout)

    def test_recall_requires_a_query(self):
        result = self.run_cli("recall", "--root", self.tmp)
        self.assertEqual(1, result.returncode)
        self.assertIn("query is required", result.stdout)


if __name__ == "__main__":
    unittest.main()
