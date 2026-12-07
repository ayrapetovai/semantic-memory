"""Request rate limiting."""

import time

_BUCKET = {}


class RateLimiter:
    """Token-bucket limiter: every call must pass through allow()."""

    def __init__(self, capacity, refill_per_sec):
        self.capacity = capacity
        self.refill_per_sec = refill_per_sec

    def allow(self, key, cost=1):
        """True when the call fits the budget; tokens refill with elapsed time."""
        now = time.monotonic()
        tokens, last = _BUCKET.get(key, (float(self.capacity), now))
        tokens = min(self.capacity, tokens + (now - last) * self.refill_per_sec)
        if tokens < cost:
            _BUCKET[key] = (tokens, now)
            return False
        _BUCKET[key] = (tokens - cost, now)
        return True