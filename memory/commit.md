# commit

## Decision stream

- (2026-12-02) Keep commits clean: never commit caches such as `.models/`, `.venv/`, index databases, or XDG index caches.
- (2026-12-02, superseded 2026-12-07) This repo's `memory/` is local project memory and is gitignored; it is not committed unless a project deliberately chooses to track it.
- (2026-12-07) This repo's `memory/` is tracked by git: the project memory decision stream is shared across developers, machines and agent sessions; facts are reviewed like code before committing (secrets are already redacted at write time). Supersedes the 2026-12-02 local-only decision.
