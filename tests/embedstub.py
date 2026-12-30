r"""Unit-suite embedding stub (P12).

install() turns on the SEMANTIC_MEMORY_EMBED_FAKE hook: embed.embed
returns deterministic fakevec hash vectors, no model load, no fastembed
inference. Test modules call install() at import time so every vector
branch (rank merge, fill test, dedupe thresholds, _vec) exercises the
real code paths for free.

The hook is a production env flag (embed.py), not a monkeypatch: the
same flag travels to CLI subprocesses (test_cli run_cli), so subprocess
vectors match the in-process ones. Tests that need a custom vector
behaviour still patch embed.embed / search._vec directly — their patch
wins over the hook.
"""

import os


def install():
    """Enable the fake-embedding hook for this process (idempotent)."""
    os.environ["SEMANTIC_MEMORY_EMBED_FAKE"] = "1"