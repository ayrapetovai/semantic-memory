r"""SQLite schema: facts (topics), code symbols, calls, references, embeddings.

Fact ids live inside the topic range (config.TOPIC_SPAN); symbol ids are assigned
per file by codeindex.file_base. FTS5 and vectors exist for both kinds, but in
separate tables, so code search does not interfere with fact search.
"""

import os
import re
import sqlite3

from . import config


def _regexp(pattern, value):
    """SQLite REGEXP operator: 1 when re.search finds `pattern` in `value`."""
    if pattern is None or value is None:
        return None
    return 1 if re.search(pattern, value) else 0


# Index databases hold only derived data: facts are rebuilt from memory/*.md and
# code is reindexed from the worktree. A schema from another version is therefore
# discarded rather than migrated in place.
# v2: fact_fts gained the porter stemmer (P7.1) — prose questions ("floors")
# now match their answer ("floor") through FTS; sym_fts stays exact-token.
SCHEMA_VERSION = "2"
SCHEMA_VERSION_KEY = "schema_version"
# The embedding model the vectors in this database were produced by. Vectors
# are model-specific (dimension and semantics), so a database stamped with
# another model is reset on connect — the index is disposable, facts rebuild
# from memory/*.md and code from the worktree. Without the stamp, switching
# SEMANTIC_MEMORY_MODEL (or the default) would mix two models' vectors in one
# table and silently corrupt cosine rankings. Two processes pointing at one
# database with different models would keep resetting each other — do not do
# that; a shared SEMANTIC_MEMORY_DB must stay on one model.
MODEL_KEY = "embedding_model"

SCHEMA = """
CREATE TABLE IF NOT EXISTS meta (k TEXT PRIMARY KEY, v TEXT);

CREATE TABLE IF NOT EXISTS fact (
  id INTEGER PRIMARY KEY, topic TEXT, num INTEGER, text TEXT,
  added TEXT, superseded TEXT
);
CREATE VIRTUAL TABLE IF NOT EXISTS fact_fts USING fts5(
  text, topic UNINDEXED, tokenize='porter unicode61 remove_diacritics 2'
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

_SCHEMA_TABLES = (
    "fact_fts", "fact_vec", "fact",
    "sym_fts", "sym_vec", "sym",
    "call", "ref", "file", "meta",
)


def _schema_version(con):
    """Version recorded in an existing database, or None when it has no meta."""
    has_meta = con.execute(
        "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'meta'"
    ).fetchone()
    return meta_get(con, SCHEMA_VERSION_KEY) if has_meta else None


def _reset_schema(con):
    """Drop disposable index tables and recreate the current schema."""
    for table in _SCHEMA_TABLES:
        con.execute("DROP TABLE IF EXISTS " + table)
    con.executescript(SCHEMA)
    meta_set(con, SCHEMA_VERSION_KEY, SCHEMA_VERSION)
    meta_set(con, MODEL_KEY, config.MODEL_NAME)


def connect(db_path=None):
    path = db_path or config.db_path(os.getcwd())
    parent = os.path.dirname(path)
    if parent:
        os.makedirs(parent, exist_ok=True)
    con = sqlite3.connect(path)
    con.create_function("regexp", 2, _regexp)
    con.execute("PRAGMA journal_mode=WAL")
    con.execute("PRAGMA busy_timeout=5000")
    if (_schema_version(con) != SCHEMA_VERSION
            or meta_get(con, MODEL_KEY) != config.MODEL_NAME):
        _reset_schema(con)
    con.commit()
    return con


def meta_get(con, k):
    row = con.execute("SELECT v FROM meta WHERE k = ?", (k,)).fetchone()
    return row[0] if row else None


WAL_SUFFIXES = ("", "-wal", "-shm")


def remove_db(path, strict=False):
    """Delete a database and its WAL/SHM companions; missing files are fine.

    strict=True propagates an OSError instead of ignoring it, for callers that
    must know whether the files really went away.
    """
    removed = []
    for suffix in WAL_SUFFIXES:
        name = path + suffix
        try:
            os.remove(name)
            removed.append(name)
        except FileNotFoundError:
            continue
        except OSError:
            if strict:
                raise
    return removed


def meta_set(con, k, v):
    con.execute("INSERT OR REPLACE INTO meta (k, v) VALUES (?, ?)", (k, v))


VEC_GEN = "vecgen"


def bump_vecgen(con):
    """Advance the generation stamp of the embedding tables.

    search keeps the unpacked embedding matrix in memory, and a write to
    fact_vec/sym_vec does not change ids or row counts when a file is reindexed
    with the same number of symbols. The stamp is what makes a rebuild — also one
    made by another process — invalidate that cache on the next query.
    """
    con.execute(
        "INSERT INTO meta (k, v) VALUES (?, '1') "
        "ON CONFLICT(k) DO UPDATE SET v = CAST(v AS INTEGER) + 1", (VEC_GEN,))
