# bench

## Decision stream

- (2026-11-23) The A/B effectiveness harness is reporting-only, not a CI gate: three deterministic tasks, three runs per condition; condition ON attaches the plugin and this repo's MCP server, condition OFF disables the plugin and overrides the MCP server with `/usr/bin/false`.
- (2026-11-23) OpenCode 2.1.3 ignores `mcp.servers.<name>.disabled: true`; to give a benchmark session no MCP tools, override each server with `type: "local"` and `command: ["/usr/bin/false"]`.
- (2026-11-23) A/B scoring is file-based, not self-reported: deterministic checks on the fixture repository plus the final answer; the OFF condition must leave no plugin-written memory in its fixture. Scenario-seeded files (the `decision` scenario's `memory/decisions.md`) exist in both fixtures by design — stimulus, not plugin side-effect.
- (2026-11-23) Session token/cost metrics come from `opencode session export <sid>` run inside the fixture directory; the export has message tokens and cost but not the system prompt, so injected memory size is inferred from input-token deltas.
