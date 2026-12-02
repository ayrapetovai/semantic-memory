r"""Cheap file-freshness checks for indexed code.

The index stores the file mtime at parse time. A query compares it with the current
mtime, so a normal search does not read or hash file contents again. A changed
mtime marks the indexed symbols as an old snapshot; `index_rebuild` refreshes them.
"""

import os
import stat

from . import config

_stat = os.stat


def _state(root, rel_path, mtime_ns, indexed_at=None):
    """Compare one stored file row with disk; shared by file_state and summarize."""
    state = {"path": rel_path, "indexed": True, "stale": True, "reason": None,
             "indexed_at": indexed_at, "mtime_ns": mtime_ns,
             "disk_mtime_ns": None}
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
    if mtime_ns is None:
        state.update(stale=None, reason="metadata_unknown")
    elif st.st_mtime_ns != mtime_ns:
        state.update(stale=True, reason="mtime_changed")
    return state


def file_state(con, root, rel_path):
    """Freshness of one indexed file, as a plain dict.

    `stale` is True when the file changed or disappeared after indexing, False when
    the stored mtime matches, and None when an old database has no mtime metadata.
    """
    row = con.execute(
        "SELECT mtime_ns, indexed_at FROM file WHERE path = ?",
        (rel_path,)).fetchone()
    if not row:
        return {"path": rel_path, "indexed": False, "stale": True,
                "reason": "not_indexed", "indexed_at": None,
                "mtime_ns": None, "disk_mtime_ns": None}
    return _state(root, rel_path, row[0], row[1])


def summarize(con, root):
    """Count indexed files that changed or disappeared since indexing.

    One query plus one stat per file, no hashing. Rows written before the mtime
    metadata existed are unknown, not stale; an unreadable path counts as stale.
    """
    if not root:
        return {"staleFiles": None, "missingFiles": None}
    stale = missing = 0
    for rel_path, mtime_ns in con.execute("SELECT path, mtime_ns FROM file"):
        state = _state(root, rel_path, mtime_ns)
        if state["reason"] == "missing":
            missing += 1
        elif state["stale"] is True:
            stale += 1
    return {"staleFiles": stale, "missingFiles": missing}


def marker(state):
    """Compact text marker for a stale result; empty when fresh or unknown."""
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
