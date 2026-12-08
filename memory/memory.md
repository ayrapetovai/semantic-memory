# memory

## Decision stream

- (2026-12-02) `memory/*.md` is the local source of truth for project decisions; one bullet is one decision.
- (2026-12-02) No raw prompts, per-run numbers as standing facts, or facts from other repositories/fixtures in memory; dated gate/acceptance lines (e.g. "215 unit OK, bench 17 OK") are run records, not standing numbers, and are allowed. `memory_lint` reports duplicates, near-duplicates, undated and stale bullets.
- (2026-12-02) Outdated facts are rewritten or deleted in place; obsolete bullets are not kept under archive. Superseded bullets stay inline as markers — `- (date, superseded date) text` (convention recorded in `#semantic-memory`) — annotated, not archived: they remain in the file but are never indexed or injected.
