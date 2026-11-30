r"""Move a per-root index between the legacy .indexes and the XDG cache."""

import os
import shutil
import sqlite3

from . import config

SUFFIXES = ("", "-wal", "-shm")


class MigrationError(Exception):
    """A migration could not be completed safely."""


def _remove(path):
    """Remove path and its WAL/SHM companions; missing files are fine."""
    removed = []
    for suffix in SUFFIXES:
        name = path + suffix
        try:
            os.remove(name)
            removed.append(name)
        except FileNotFoundError:
            continue
        except OSError as exc:
            raise MigrationError("could not remove %s: %s" % (name, exc))
    return removed


def _discard(path):
    for suffix in SUFFIXES:
        try:
            os.remove(path + suffix)
        except OSError:
            pass


def _lock(path):
    """Open the source and take an exclusive lock; fail if another process uses it."""
    try:
        con = sqlite3.connect(path)
    except sqlite3.Error as exc:
        raise MigrationError("cannot open %s: %s" % (path, exc))
    try:
        con.execute("PRAGMA busy_timeout=0")
        con.execute("PRAGMA locking_mode=EXCLUSIVE")
        row = con.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()
        if row and row[0]:
            raise MigrationError("index is in use: %s" % path)
        con.execute("BEGIN EXCLUSIVE")
        con.rollback()
        return con
    except Exception as exc:
        con.close()
        if isinstance(exc, MigrationError):
            raise
        if isinstance(exc, sqlite3.Error):
            raise MigrationError("index is in use or unreadable: %s (%s)" % (path, exc))
        raise


def _copy(source, dest):
    """Copy the database and any sidecars to a temporary destination."""
    os.makedirs(os.path.dirname(dest), exist_ok=True)
    for suffix in SUFFIXES:
        src = source + suffix
        if os.path.exists(src):
            shutil.copy2(src, dest + suffix)


def _verify(path, root):
    """Check the copied database before the source is removed."""
    try:
        con = sqlite3.connect(path)
        try:
            row = con.execute("PRAGMA integrity_check").fetchone()
            if not row or row[0] != "ok":
                detail = row[0] if row else "no result"
                raise MigrationError("copied index failed integrity_check: %s" % detail)
            stored = con.execute("SELECT v FROM meta WHERE k = 'root'").fetchone()
        finally:
            con.close()
    except sqlite3.Error as exc:
        raise MigrationError("copied index is unreadable: %s" % exc)
    if stored and os.path.normcase(os.path.realpath(stored[0])) != \
            os.path.normcase(os.path.realpath(root)):
        raise MigrationError("index belongs to %s, not %s" % (stored[0], root))


def _install(tmp, dest):
    """Replace the destination with the verified temporary copy."""
    _remove(dest)
    for suffix in SUFFIXES:
        if os.path.exists(tmp + suffix):
            os.replace(tmp + suffix, dest + suffix)


def migrate_index(root, to_legacy=False, force=False):
    """Move one root's index; return (source, destination, moved).

    Without ``--force`` an existing destination is refused. The source is
    checkpointed and locked first, the copy is verified, and only then are the
    old files removed.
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
    if os.path.abspath(source) == os.path.abspath(dest):
        if os.path.exists(source):
            return source, dest, False
        raise MigrationError("no index found at %s" % source)
    if not os.path.exists(source):
        if os.path.exists(dest):
            return source, dest, False
        raise MigrationError("no index found at %s" % source)
    if os.path.exists(dest) and not force:
        raise MigrationError("destination already exists: %s (use --force)" % dest)

    os.makedirs(os.path.dirname(dest), exist_ok=True)
    con = _lock(source)
    tmp = dest + ".migrate-%d" % os.getpid()
    try:
        _copy(source, tmp)
        _verify(tmp, root)
        _install(tmp, dest)
        tmp = None
    finally:
        if tmp:
            _discard(tmp)
        con.close()
    _remove(source)
    return source, dest, True
