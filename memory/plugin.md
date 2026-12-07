# plugin

## Decision stream

- (2026-11-23) Plugin delivery: `init.py --plugin` copies `.opencode/plugins/semantic-memory` into the code root (cwd or `SEMANTIC_MEMORY_ROOT`), idempotent by sha256; foreign edits are skipped unless `--force`, then the bridge is pinged.
- (2026-11-23) A plugin outside this repository must name the interpreter via `options.python` or `SEMANTIC_MEMORY_PYTHON`, otherwise the bridge cannot import `semantic_memory`.
- (2026-11-23) `init.py --print` prints the opencode.jsonc block: local MCP server plus the plugin with its absolute path and python option.
- (2026-11-23) `tests/test_init_plugin.py` covers state, install, idempotence, foreign-edit skip, repository-root no-op, snippet JSON and bridge ping.
- (2026-11-23) OpenCode V2 `ctx.event.subscribe({types})` still delivers unrelated events; drop the pending memory note only on failed/interrupted, not on every event.
- (2026-11-23) OpenCode resends the full transcript on every model call — inherent to stateless LLM APIs, not caused by these hooks.
- (2026-11-23) Cost knobs: `distill:false` (default) disables auxiliary LLM calls; `inject:true` keeps the recall block; `captureChat:false` (default) stops writing user turns; `recallK` bounds injection.
- (2026-11-23) With `options.model` set, distill uses `ctx.experimental.generate.text` (capped prompt, no session history); without it, `ctx.session.generate` resends the whole session context — the reason distill is opt-in.
- (2026-12-02) This repository has no project opencode.jsonc; the plugin is auto-discovered from `.opencode/plugins/`. It can also be enabled from an OpenCode config file, and fixture configs fully control plugin state for benchmark runs.
- (2026-11-23) Pure plugin helpers live in `.opencode/plugins/semantic-memory/lib.mjs` (with `lib.d.mts` types); `tests/plugin/lib.test.mjs` tests them with `node:test`. The bridge restarts at most three times with 1/5/15 s backoff and queues up to 64 requests while down; request timeout is 10 s (30 s for reindex).
- (2026-12-07) P5 drift alerts: the dedup window is a plugin option `driftDedup` (settable in opencode.jsonc like the other options), values `session` | `turn` | `edit`, default `turn`; an unknown value falls back to `turn`.
- (2026-12-07) P5 drift alerts: multi-file `apply_patch` is in scope — `editedPaths` returns a list of all parsed patch paths (deduped) instead of skipping multi-file patches; downstream caps still apply (bridge checks at most 10 paths, the alert covers at most 3 files).
- (2026-12-07) P5 drift alerts: the bridge batch command reuses the name `decisions_for` (takes a `paths` list, returns per-file results) rather than minting a new `governed` command; the MCP tool `decisions_for` keeps its single path/symbol shape.
- (2026-12-07) P5 drift alerts trigger on `edit`, `write` and `apply_patch` (the plugin's WRITE_TOOLS); the trigger set is not narrowed.
- (2026-12-07) P5 drift alerts are default ON (`driftAlerts: false` opts out): a nudge-only, one-shot `<drift-alert>` block injected via the context hook after the existing `execute.after` reindex, computed at query time through the bridge `decisions_for` batch call — no enforcement, no new MCP tool (count stays 20).
