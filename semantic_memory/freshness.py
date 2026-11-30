r"""Cheap file-freshness checks for indexed code.

The index stores the file mtime at parse time. A query compares it with the current
mtime, so a normal search does not read or hash file contents again. A changed
mtime marks the indexed symbols as an old snapshot; `index_rebuild` refreshes them.
"""

import os
import stat

from . import config

_stat = os.stat


def file_state(con, root, rel_path):
    """Freshness of one indexed file, as a plain dict.

    `stale` is True when the file changed or disappeared after indexing, False when
    the stored mtime matches, and None when an old database has no mtime metadata.
    """
    row = con.execute(
        "SELECT mtime_ns, indexed_at FROM file WHERE path = ?",
        (rel_path,)).fetchone()
    state = {"path": rel_path, "indexed": row is not None, "stale": True,
             "reason": "not_indexed",
             "indexed_at": row[1] if row else None,
             "mtime_ns": row[0] if row else None, "disk_mtime_ns": None}
    if not row:
        return state

    full = config.safe_path(root, rel_path)
    if full is None:
        state["reason"] = "unreadable"
        return state
    try:
        st = _stat(full)
    except OSError:
        state["reason"] = "missing"
        return state
    state["disk_mtime_ns"] = st.st_mtime_ns
    if not stat.S_ISREG(st.st_mode):
        state["reason"] = "unreadable"
        return state

    state.update(stale=False, reason=None)
    if row[0] is None:
        state.update(stale=None, reason="metadata_unknown")
    elif st.st_mtime_ns != row[0]:
        state.update(stale=True, reason="mtime_changed")
    return state


def marker(state):
    """Compact text marker for a stale result; empty when the file is fresh."""
    if not state or state.get("stale") is not True:
        return ""
    if state.get("reason") == "missing":
        return " [stale: file missing]"
    if state.get("reason") == "mtime_changed":
        return " [stale: file changed]"
    if state.get("reason") == "not_indexed":
        return " [not indexed]"
    return " [stale]"


def snapshot_note(state):
    """Note for a symbol body whose lines may no longer match the file."""
    if not state or state.get("stale") is not True:
        return ""
    if state.get("reason") == "missing":
        return "indexed snapshot; file is missing"
    return "indexed snapshot; file changed since indexing"
