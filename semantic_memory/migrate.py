r"""Move a per-root index between the legacy .indexes and the XDG cache."""

import os
import sqlite3

from . import config, db


class MigrationError(Exception):
    """A migration could not be completed safely."""


def _lock(path):
    """Open and checkpoint the source; fail if another process still holds it."""
    try:
        con = sqlite3.connect(path)
    except sqlite3.Error as exc:
        raise MigrationError("cannot open %s: %s" % (path, exc))
    try:
        con.execute("PRAGMA busy_timeout=0")
        con.execute("PRAGMA locking_mode=EXCLUSIVE")
        busy = con.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()[0]
        con.execute("BEGIN EXCLUSIVE")
    except sqlite3.Error as exc:
        con.close()
        raise MigrationError("index is in use or unreadable: %s (%s)" % (path, exc))
    con.rollback()
    if busy:
        con.close()
        raise MigrationError("index is in use: %s" % path)
    return con


def _copy(con, dest):
    """Copy the database to a temporary destination via SQLite's backup API."""
    db.remove_db(dest)
    tmp_con = sqlite3.connect(dest)
    try:
        con.backup(tmp_con)
    finally:
        tmp_con.close()


def _verify(path, root):
    """Check the copied database before the source is removed."""
    try:
        con = sqlite3.connect(path)
        try:
            row = con.execute("PRAGMA integrity_check").fetchone()
            if not row or row[0] != "ok":
                detail = row[0] if row else "no result"
                raise MigrationError("copied index failed integrity_check: %s" % detail)
            stored = db.meta_get(con, "root")
        finally:
            con.close()
    except sqlite3.Error as exc:
        raise MigrationError("copied index is unreadable: %s" % exc)
    if stored and os.path.normcase(os.path.realpath(stored)) != \
            os.path.normcase(os.path.realpath(root)):
        raise MigrationError("index belongs to %s, not %s" % (stored, root))


def _install(tmp, dest):
    """Replace the destination with the verified copy."""
    db.remove_db(dest, strict=True)
    os.replace(tmp, dest)


def migrate_index(root, to_legacy=False, force=False):
    """Move one root's index; return (source, destination, moved).

    Without ``--force`` an existing destination is refused. The source is
    checkpointed, checked for other users, copied through SQLite's backup API
    into a temporary file, verified, installed, and only then removed. The copy
    is a consistent snapshot of committed data; WAL sidecars are rebuilt on the
    next write instead of carried over.
    """
    if config.DB:
        raise MigrationError(
            "SEMANTIC_MEMORY_DB is set; there is no per-root index to migrate")
    if os.environ.get("SEMANTIC_MEMORY_INDEX_DIR"):
        raise MigrationError(
            "SEMANTIC_MEMORY_INDEX_DIR is set; unset it to migrate the per-root index")

    legacy = config.legacy_db_path(root)
    cache = config.cache_db_path(root)
    source, dest = (cache, legacy) if to_legacy else (legacy, cache)
    if not os.path.exists(source) or os.path.abspath(source) == os.path.abspath(dest):
        if os.path.exists(dest):
            return source, dest, False
        raise MigrationError("no index found at %s" % source)
    if os.path.exists(dest) and not force:
        raise MigrationError("destination already exists: %s (use --force)" % dest)

    os.makedirs(os.path.dirname(dest), exist_ok=True)
    con = _lock(source)
    tmp = dest + ".migrate-%d" % os.getpid()
    try:
        _copy(con, tmp)
        _verify(tmp, root)
        _install(tmp, dest)
        tmp = None
    except (OSError, sqlite3.Error) as exc:
        raise MigrationError("could not move %s to %s: %s" % (source, dest, exc))
    finally:
        if tmp:
            db.remove_db(tmp)
        con.close()
    try:
        db.remove_db(source, strict=True)
    except OSError as exc:
        raise MigrationError("could not remove %s: %s" % (source, exc))
    return source, dest, True
