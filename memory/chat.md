# chat

## Decision stream

- (2026-11-23) Raw user prompts are not facts: `captureChat` is off by default and `chat` is excluded from recall injection.
- (2026-11-23) All user-facing strings in semantic-memory must be English.
- (2026-11-23) Per-run index counts belong in `index_stats`, never in a memory topic.
