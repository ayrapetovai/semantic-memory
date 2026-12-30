r"""P7.1: porter stemming on fact_fts only, and the v1 → v2 schema reset.

The tokenizer is pinned from both sides: a fact containing "floor" must match
the query "floors" through fact_fts (porter stems both sides of the quoted-OR
MATCH), while sym_fts keeps exact-token unicode61 — code identifiers are
already fragment-split by unicode61, so stemming them would merge distinct
tokens with no documented benefit. The migration test builds a v1 database by
hand (the old tokenizer string) and pins the reset-and-rebuild path.
"""

import os
import sqlite3
import sys
import tempfile
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

import embedstub  # noqa: E402

embedstub.install()

from semantic_memory import config, db, mcp_server, search  # noqa: E402

# The pre-P7 schema, verbatim: fact_fts with unicode61 only. Built by hand so
# the migration test does not drift with db.py.
V1_SCHEMA = """
CREATE TABLE IF NOT EXISTS meta (k TEXT PRIMARY KEY, v TEXT);

CREATE TABLE IF NOT EXISTS fact (
  id INTEGER PRIMARY KEY, topic TEXT, num INTEGER, text TEXT,
  added TEXT, superseded TEXT
);
CREATE VIRTUAL TABLE IF NOT EXISTS fact_fts USING fts5(
  text, topic UNINDEXED, tokenize='unicode61 remove_diacritics 2'
);
CREATE TABLE IF NOT EXISTS fact_vec (id INTEGER PRIMARY KEY, emb BLOB);

CREATE TABLE IF NOT EXISTS file (
  path TEXT PRIMARY KEY, lang TEXT, lines INTEGER, bytes INTEGER,
  hash TEXT, summary TEXT, imports TEXT, mtime_ns INTEGER, indexed_at TEXT
);
CREATE TABLE IF NOT EXISTS sym (
  id INTEGER PRIMARY KEY, file TEXT, name TEXT, qual TEXT, kind TEXT,
  start INTEGER, end INTEGER, sig TEXT, doc TEXT, body TEXT
);
CREATE VIRTUAL TABLE IF NOT EXISTS sym_fts USING fts5(
  text, file UNINDEXED, lang UNINDEXED, tokenize='unicode61 remove_diacritics 2'
);
CREATE TABLE IF NOT EXISTS sym_vec (id INTEGER PRIMARY KEY, emb BLOB);

CREATE TABLE IF NOT EXISTS call (
  sym_id INTEGER, callee TEXT, callee_qual TEXT, kind TEXT, file TEXT, line INTEGER
);
CREATE TABLE IF NOT EXISTS ref (
  name TEXT, file TEXT, line INTEGER
);
CREATE INDEX IF NOT EXISTS ix_sym_name ON sym(name);
CREATE INDEX IF NOT EXISTS ix_sym_file ON sym(file);
CREATE INDEX IF NOT EXISTS ix_call_callee ON call(callee);
CREATE INDEX IF NOT EXISTS ix_call_callee_qual ON call(callee_qual);
CREATE INDEX IF NOT EXISTS ix_ref_name ON ref(name);
"""

FLOOR_FACT = "Recall floor: keep MIN_VECTOR_SIM at 0.45 so nonsense queries ride weak vectors."
REDACT_FACT = "Secret redaction runs before write, never after."


class StemmingTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.con = db.connect(os.path.join(self.tmp, "index.db"))
        self._insert(1, "measurement", 8, FLOOR_FACT)
        self._insert(2, "security", 3, REDACT_FACT)

    def _insert(self, rid, topic, num, text):
        self.con.execute(
            "INSERT INTO fact (id, topic, num, text, added, superseded)"
            " VALUES (?, ?, ?, ?, NULL, NULL)", (rid, topic, num, text))
        self.con.execute(
            "INSERT INTO fact_fts (rowid, text, topic) VALUES (?, ?, ?)",
            (rid, text, topic))
        self.con.commit()

    def test_porter_matches_plural_query_against_singular_fact(self):
        # "floors" must match the indexed "floor" — the Q-B/T9 morphology gap.
        # The query carries no token that exact-matches the fact, so only
        # stemming can produce the hit.
        ids = search._fts(self.con, "fact_fts", "the relevance floors", 5)
        self.assertIn(1, ids)

    def test_porter_matches_secrets_redacted_pair(self):
        # The Q-B bridge: porter merges secret/secrets and redaction/redacted.
        # No exact-match token in the query — unicode61 returns nothing here.
        ids = search._fts(self.con, "fact_fts", "secrets redacted", 5)
        self.assertIn(2, ids)

    def test_search_facts_end_to_end_through_porter(self):
        # The hybrid path benefits with no query-side change: the quoted-OR
        # MATCH construction stems symmetrically. fact_vec is empty, so the hit
        # can only come from the FTS side.
        hits = search.search_facts(self.con, "the relevance floors", k=5)
        self.assertTrue(hits)
        self.assertEqual(hits[0]["topic"], "measurement")
        self.assertEqual(hits[0]["num"], 8)
        self.assertEqual(hits[0]["via"], "fts")

    def test_sym_fts_stays_exact_token(self):
        # sym_fts keeps unicode61: "vecgens" must NOT match "bump_vecgen"
        # (porter would stem it), while the fragment "vecgen" still matches —
        # unicode61 splits identifiers on underscores, exactly as before P7.1.
        self.con.execute(
            "INSERT INTO sym_fts (rowid, text, file, lang)"
            " VALUES (1, 'def bump_vecgen(con): advance the stamp', 'mcp_server.py', 'python')")
        self.con.commit()
        self.assertEqual(search._fts(self.con, "sym_fts", "vecgens", 5), [])
        self.assertEqual(search._fts(self.con, "sym_fts", "vecgen", 5), [1])


class SchemaMigrationTest(unittest.TestCase):
    def test_v1_database_resets_and_open_db_rebuilds_facts(self):
        tmp = tempfile.mkdtemp()
        db_path = os.path.join(tmp, "index.db")
        # A v1 database by hand: old tokenizer string, version "1", one legacy
        # fact row that the reset must discard.
        con = sqlite3.connect(db_path)
        con.executescript(V1_SCHEMA)
        db.meta_set(con, db.SCHEMA_VERSION_KEY, "1")
        con.execute(
            "INSERT INTO fact (id, topic, num, text, added, superseded)"
            " VALUES (7, 'legacy', 7, 'old fact about floors', NULL, NULL)")
        con.execute(
            "INSERT INTO fact_fts (rowid, text, topic) VALUES (7, 'old fact about floors', 'legacy')")
        con.commit()
        con.close()

        # open_db on the v1 file: the version mismatch triggers the reset, and
        # the fact rebuild repopulates from the tracked memory files.
        memory_dir = os.path.join(tmp, "memory")
        os.makedirs(memory_dir)
        with open(os.path.join(memory_dir, "measurement.md"), "w", encoding="utf-8") as f:
            f.write("# measurement\n\n## Decision stream\n\n- (2026-12-09) "
                    + FLOOR_FACT + "\n")
        old_cwd, old_memory, old_db = os.getcwd(), config.MEMORY_DIR, config.DB
        os.chdir(tmp)
        config.MEMORY_DIR = memory_dir
        config.DB = db_path
        try:
            con = mcp_server.open_db(scan_code=False)
            self.assertEqual(db.meta_get(con, db.SCHEMA_VERSION_KEY), "2")
            legacy = con.execute("SELECT COUNT(*) FROM fact WHERE topic = 'legacy'").fetchone()[0]
            self.assertEqual(legacy, 0)  # the reset discarded the v1 rows
            # The rebuilt fact is searchable through the porter tokenizer —
            # no query-side change needed (verification 1 of the P7 plan).
            ids = search._fts(con, "fact_fts", "floors", 5)
            self.assertTrue(ids)
            rebuilt = con.execute("SELECT topic FROM fact WHERE id = ?",
                                  (ids[0],)).fetchone()
            self.assertEqual(rebuilt[0], "measurement")
            con.close()
        finally:
            os.chdir(old_cwd)
            config.MEMORY_DIR = old_memory
            config.DB = old_db

    def test_model_mismatch_resets_and_stamps(self):
        # Vector semantics and dimension belong to the embedding model: a
        # database stamped with another model — or stamped before the stamp
        # existed (a MiniLM-era index upgrading to the Qwen3 default) — is
        # reset on connect; a matching stamp keeps the data.
        tmp = tempfile.mkdtemp()
        db_path = os.path.join(tmp, "index.db")

        con = sqlite3.connect(db_path)
        con.executescript(db.SCHEMA)
        db.meta_set(con, db.SCHEMA_VERSION_KEY, db.SCHEMA_VERSION)
        con.execute(
            "INSERT INTO sym (id, file, name, qual, kind, start, end)"
            " VALUES (1, 'old.py', 'legacy', 'legacy', 'function', 1, 2)")
        con.commit()
        con.close()

        # No model stamp yet → the version matches but the model does not:
        # reset discards the foreign rows and stamps the current model.
        con = db.connect(db_path)
        self.assertEqual(db.meta_get(con, db.MODEL_KEY), config.MODEL_NAME)
        legacy = con.execute(
            "SELECT COUNT(*) FROM sym WHERE id = 1").fetchone()[0]
        self.assertEqual(legacy, 0)
        con.close()

        # A second connect on the same model: the stamp matches, data stays.
        con = db.connect(db_path)
        con.execute(
            "INSERT INTO sym (id, file, name, qual, kind, start, end)"
            " VALUES (2, 'new.py', 'keeper', 'keeper', 'function', 1, 2)")
        con.commit()
        con.close()
        con = db.connect(db_path)
        keeper = con.execute(
            "SELECT COUNT(*) FROM sym WHERE id = 2").fetchone()[0]
        self.assertEqual(keeper, 1)
        con.close()


if __name__ == "__main__":
    unittest.main()