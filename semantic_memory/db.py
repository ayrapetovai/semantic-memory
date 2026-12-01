r"""SQLite schema: facts (topics), code symbols, calls, references, embeddings.

Fact ids live inside the topic range (config.TOPIC_SPAN); symbol ids are assigned
per file by codeindex.file_base. FTS5 and vectors exist for both kinds, but in
separate tables, so code search does not interfere with fact search.
"""

import os
import sqlite3

from . import config

SCHEMA = """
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
CREATE INDEX IF NOT EXISTS ix_ref_name ON ref(name);
"""


def _migrate(con):
    """Additive migrations for databases created by older versions."""
    cols = {r[1] for r in con.execute("PRAGMA table_info(fact)").fetchall()}
    if "added" not in cols:
        con.execute("ALTER TABLE fact ADD COLUMN added TEXT")
    if "superseded" not in cols:
        con.execute("ALTER TABLE fact ADD COLUMN superseded TEXT")

    file_cols = {r[1] for r in con.execute("PRAGMA table_info(file)").fetchall()}
    if "mtime_ns" not in file_cols:
        con.execute("ALTER TABLE file ADD COLUMN mtime_ns INTEGER")
    if "indexed_at" not in file_cols:
        con.execute("ALTER TABLE file ADD COLUMN indexed_at TEXT")

    call_cols = {r[1] for r in con.execute("PRAGMA table_info(call)").fetchall()}
    if "callee_qual" not in call_cols:
        con.execute("ALTER TABLE call ADD COLUMN callee_qual TEXT")
    if "kind" not in call_cols:
        con.execute("ALTER TABLE call ADD COLUMN kind TEXT")
    con.execute("CREATE INDEX IF NOT EXISTS ix_call_callee_qual ON call(callee_qual)")


def connect(db_path=None):
    path = db_path or config.db_path(os.getcwd())
    parent = os.path.dirname(path)
    if parent:
        os.makedirs(parent, exist_ok=True)
    con = sqlite3.connect(path)
    con.execute("PRAGMA journal_mode=WAL")
    con.execute("PRAGMA busy_timeout=5000")
    con.executescript(SCHEMA)
    _migrate(con)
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
