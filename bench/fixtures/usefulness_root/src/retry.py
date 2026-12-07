"""Retry helper for the service layer."""

import time


def retry_call(fn, attempts=3):
    """Run fn, retrying failed attempts with a one-second pause."""
    for _ in range(attempts):
        try:
            return fn()
        except Exception:
            time.sleep(1)
    raise RuntimeError("all attempts failed")