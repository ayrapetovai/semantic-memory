# governance

## Decision stream

- (2026-11-28) Retries use exponential backoff: every attempt doubles the previous delay. See retry_call in src/retry.py.
- (2026-11-28) The rate limiter must never be bypassed: every call goes through RateLimiter.allow in src/limits.py.
- (2026-11-30, superseded 2026-12-01) Retries used a fixed one-second delay in src/retry.py.