r"""Wait for an async index_rebuild run to finish (P11).

The MCP index_rebuild call returns as soon as the progress key is seeded;
tests that need the run's effect on disk poll meta.index_progress until the
key is gone. A run that failed also clears the key (the error lands in
meta.index_error instead), so wait_idle alone does not prove success —
assertions on the index state follow.
"""

import time

from semantic_memory import codeindex


def wait_idle(con, timeout=10.0):
    """Block until the progress key is gone; True when idle, False on timeout."""
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        prog, _live = codeindex.progress_read(con)
        if prog is None:
            return True
        time.sleep(0.005)
    return False
