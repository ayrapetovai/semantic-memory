# workflow

## Decision stream

- (2026-12-02) semantic-memory workflow: one agent session in one repository, with an explicit MCP layer (20 tools; see the `semantic-memory` topic for the list) and an option-driven plugin layer (recall injection, capture/distill, reindex after edits). The source of truth is `memory/*.md` in the project root.
- (2026-12-02) Workflow limitation: git writes are made only after switching to the build agent; never in Plan mode.
