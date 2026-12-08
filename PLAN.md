# Semantic-memory MCP — plan

## Gate fix: the node plugin test (decided 2026-12-07 — implemented 2026-12-08)

> Accepted by the user 2026-12-07: the project does not need nodejs locally;
> CI keeps the guarantee; the broken test gets a one-line fix. Implemented
> 2026-12-08 as step 0 (execution note at the end of this section): no
> product code changed — only the test harness, the local runner, and records.

### The finding

Closing out the `memory/` tracking commit, the `node --test tests/plugin` gate
was run on this machine for the first time — node is not installed here (no
binary anywhere, though the gate is in the rhythm), so it had been **silently
never run locally**; a throwaway v22.12.0 was fetched into `/tmp/opencode/node`
just to run it. Result: **17/18** — one deterministic failure: *"the periodic
sweep drops idle bridges"* (`tests/plugin/bridges.test.mjs:175`).

The root cause is in the test harness's fake clock, not the product code:

- `advance()` reschedules an interval with
  `jobs.set(id, { fn: job.fn, at: job.at + job.every })` (line 36) — **dropping
  `every`**. On the next fire the job takes the one-shot branch and is deleted,
  so every "interval" fires exactly twice and dies.
- In the failing test the sweep fires at t=2000 and t=3000 — too early to
  evict (2000 < the 5000 ms idle window) — then never fires again, and the
  bridge stays in the registry. Manual `evictIdle(7000)` evicts correctly: the
  product code is fine. Verified with an instrumented repro.
- **Broken since birth:** test and harness were both born in `3563f01`
  (2026-11-23); neither file has been touched since. The failure is
  deterministic pure-JS logic, independent of node version.
- `origin/main` contains both the broken test (`3563f01`) and the CI `plugin`
  job that runs it (`.github/workflows/tests.yml:61–68`, added in `8d36667`;
  `setup-node@v4`, node 20), so every CI run since then has faced the failure —
  CI is likely red. Could not verify remotely from this machine (GitHub API
  unreachable; the remote is ssh-only).

The product runtime never needed node (OpenCode embeds Bun; the plugin's
`package.json` is a module-resolution marker; no build/typecheck step exists
anywhere in the repo). The test gate was the only consumer — and it silently
skipped, which is how a broken test survived two weeks.

### Decision (accepted 2026-12-07)

1. **The project does not need nodejs locally.**
2. **CI remains the guarantee.** The `plugin` job keeps running
   `node --test tests/plugin` on every push/PR; that is where the JS logic is
   verified.
3. **The local gate becomes conditional and loud:** run the plugin tests only
   if a JS runtime (`node` or `bun`) is present; otherwise print a visible
   `SKIP (no JS runtime; CI enforces)`. The mechanism (a small runner such as
   `tests/plugin/run.sh`, or a rhythm note) is an implementation detail. The
   silence that let the failure hide is eliminated either way.
4. **One-line fix for the fake clock** (test-only, `bridges.test.mjs:36`):
   keep `every` when rescheduling —
   `jobs.set(id, { fn: job.fn, at: job.at + job.every, every: job.every })`.
   Only the sweep test exercises an interval that must fire more than twice
   (verified 2026-12-07: every other test runs with the default
   `sweepMs: 10_000_000`, so its sweep never fires inside the test window), so
   nothing else is affected. The fix, plus a push, is what turns CI green.
5. **Option C kept as a P5 design input, not a commitment:** at P5.2, consider
   moving presentation logic (`formatDriftAlert`) to the bridge side — the
   drift query already crosses the bridge — leaving plugin JS as thin wiring.
   It *reduces but does not eliminate* the JS surface (`bridges.mjs` registry
   tests stay JS), so it is not a fix for this finding; decide at P5.2
   implementation time.

### Alternatives considered

- **Install node/bun on dev machines** (keep the gate strict locally):
  rejected — a dependency to remember on every machine; this machine lacked
  it, which is exactly how the gate silently skipped. Revisit only if a future
  phase genuinely needs a local JS runtime.
- **Drop the JS unit tests:** rejected — they test real logic (queueing,
  restart backoff, idle eviction); CI already provides a JS runtime, so
  dropping tests to dodge a local runner inverts the incentive.

### Consequences for the plan below

- The P5 implementation order gains **step 0** (this fix + the conditional
  runner) — independent of P5, lands first so P5's gates run honestly.
- The gates block below runs the plugin tests through the conditional runner;
  CI is unchanged and remains the guarantee.
- Records owed gains a CHANGELOG bullet and a `memory/plugin.md` fact (the
  finding, the decision, the broken-since-birth detail). README needs no
  change — the gate lives only in PLAN.md and CI (verified 2026-12-07).

### Execution note (2026-12-08)

Step 0 landed: the one-line fake-clock fix (`bridges.test.mjs` keeps `every`
when rescheduling — 18/18 verified with throwaway runtimes v20.19.0 and
v22.12.0) and the conditional runner `tests/plugin/run.sh` (node →
`node --test tests/plugin/*.test.mjs`; bun → `bun test`; else a loud
`SKIP (no JS runtime; CI enforces)`, exit 0 — all three paths verified).
One finding beyond the plan: the CI command `node --test tests/plugin`
scans the directory fine on node 20 but treats it as a module on node 22+,
so the runner uses the file-glob form, which runs on both; CI's job and
command are unchanged (node 20 is the guarantee, verified 18/18). CHANGELOG
Unreleased bullet + the `memory/plugin.md` fact recorded; README unchanged
(verified above).

## P5 — drift alerts on edit (planned 2026-12-07 — implemented 2026-12-08)

> Supersedes the P3 and P4 plans, both complete and shipped. Their full text is
> preserved in git history (`cce129d` plan → `e555f5f` P4.1 → `334531f` P4.2 →
> `fff547e` P4.3) and in `CHANGELOG.md`; this file now carries the next phase.

### Purpose and provenance

The project goal, restated 2026-12-07: help LLMs (1) refactor code, (2) validate
code sanity against the recorded behavioral decisions, and (3) improve code
review. P4 built the **reactive** half of goal 2: `decisions_for` answers "what
governs this file?" on demand, and `review_brief` composes it into a reviewer's
checklist.

P5 builds the **proactive** half: **drift alerts on edit**. The moment an edit
touches governed code, the plugin injects a nudge into the agent's context —
"your edit touched governed code; these are the recorded decisions; check
compliance" — catching drift at edit time, before it is merged, instead of
waiting for someone to run a review query. This was P4's first deferred
non-goal, "its own phase after P4 proves `decisions_for`." P4 proved it (offline
gate 1.00/1.00, Mode B T11), so this phase is unblocked.

This is a **plugin-surface** feature, not an MCP tool-surface feature. The MCP
keeps its 20 tools; the drift alert rides the OpenCode plugin's existing hook +
bridge machinery. Two surfaces change: `semantic_memory/bridge.py` (one new
command) and `.opencode/plugins/semantic-memory/` (hook wiring + pure helpers).
No schema bump, no new MCP tool, no ranking change.

### The question P4 carried over — resolved here

P4.1 deliberately kept governance resolution **query-time** (no stored link
table), noting: "revisit persistence only if a later phase (drift alerts) needs
it hot."

**Resolution: drift alerts do not need it hot. Query-time stays; no `fact_file`
table.**

- `decisions_for`'s path route is O(active facts) — ~80 facts of pure-Python
  text/link matching, microseconds. The drift alert calls it once per edit,
  path-only (no symbol route, no code-index dependency beyond what `reindex`
  already refreshes in the same hook).
- The dominant cost is the bridge round-trip, and the plugin already makes a
  bridge call per edit (`reindex`). A `governed` query adds one more lightweight
  call (the 10 s timeout class, like `recall` — not the 30 s `reindex`).
- A stored `fact_file` table would be premature optimization and would reintroduce
  the stale-on-move problem P3.2/P4.1 deliberately avoided (links follow file
  moves precisely because they resolve at query time).

The persistence trade-off P4 deferred is closed: query-time wins on both
correctness (moves) and cost (trivial at this corpus size).

### Design decisions (locked)

1. **Trigger = the existing `execute.after` write-tool hook (single hook).**
   Verified 2026-12-07: the V2 `execute.after` event carries `event.input` (and
   `sessionID`, `id`, `status`), so the edited path is read straight off the hook
   that already reindexes — **no `execute.before` hook, no per-session FIFO**.
   The alert is computed inside that one hook; no new hook domain. (See
   Verifications #2.) The trigger set stays `edit`/`write`/`apply_patch`
   (confirmed 2026-12-07 — not narrowed).
2. **Alert delivery = the existing `context` injection path, as a separate
   block.** The plugin already pushes a `<memory>` block via `event.system.push`
   in the `context` hook. The drift alert is a *separate* `<drift-alert>` system
   block — a different kind of signal (an actionable nudge, not background
   facts), one-shot per edit, deduped, capped.
3. **Bridge command `decisions_for`** (batch, path-only): `{"cmd":
   "decisions_for","paths":[...]}` → per-file decisions. Reuses the tool's name
   (user decision 2026-12-07) rather than minting `governed`; it is the *batch*
   variant the plugin needs (one call for all edited files), wrapping
   `search.decisions_for(con, path=p)` per path. The MCP tool keeps its single
   `path`/`symbol` shape. Query-time, no schema change.
4. **Default ON, opt-out `driftAlerts: false`.** Confirmed by the user
   2026-12-07. Rationale and the contrast with `distill`/`captureChat` below.
5. **A nudge, never enforcement.** The alert never blocks an edit, never
   auto-reverts, never auto-fixes. It states its boundary, like every tool
   description in this repo (P1.2 culture).
6. **Caps:** ≤ 3 files, ≤ 3 decisions per file (matching `review_brief`'s
   `REVIEW_DECISION_CAP`), bullet text truncated; one-shot (cleared after the
   `context` hook injects it); deduped per the configured window (decision #7).
7. **Dedup window is a plugin option `driftDedup`** (settable in
   `opencode.jsonc` like the other options), values `"session" | "turn" |
   "edit"`, default **`"turn"`** (user decision 2026-12-07):
   - `session` — a file+decision nudges once per session; re-editing never
     re-nags within the session.
   - `turn` (default) — a file+decision nudges once per agent turn; a *later*
     turn re-nudges.
   - `edit` — every edit to governed code nudges (no dedup).
   The window scopes the dedup key (see P5.3). An unknown value falls back to
   the default (`turn`).

### Change

#### P5.1 — bridge: the `decisions_for` command (Python)

- `semantic_memory/bridge.py`: a new branch in `handle()`:

  ```python
  if cmd == "decisions_for":
      return _decisions_for_batch(con, req)
  ```

  `_decisions_for_batch(con, req)` reads `paths` (a list, capped at 10 —
  matching `REVIEW_MAX_PATHS`), normalizes each path the same way
  `decisions_for` does (`./` and leading-`/` stripped), calls
  `search.decisions_for(con, path=p, k=3)` per path, and keeps only paths with
  `total > 0`. Returns `{"results": [{"path", "total", "hits": [...]}],
  "checked": n}`.
  - Reuses `search.decisions_for` unchanged (no new search logic); path route
    only — no `symbol`, so no code-index dependency (Verifications #3). The
    command is named `decisions_for` for consistency with the MCP tool (user
    decision 2026-12-07) but is the *batch* variant: it takes a `paths` list and
    returns per-file results, so the plugin queries all edited files in one call.
    The MCP tool `decisions_for` keeps its single `path`/`symbol` shape; the two
    share the name, not the signature.
  - Per-path hit cap of 3, a module constant mirroring
    `mcp_server.REVIEW_DECISION_CAP`.
  - Empty/absent `paths` → `{"results": [], "checked": 0}`. A miss is a signal,
    not an error (the P3.1 principle).
  - Update the module docstring's request list (the `{"cmd": ...}` lines) with
    the new command.
- Tests:
  - **In-process unit test** (the handler is currently only covered by the
    subprocess smoke script, which `unittest discover` does not collect): a new
    collected `unittest.TestCase` that calls `bridge.handle({"cmd":
    "decisions_for", "paths": [...]})` directly, with its own `MEMORY_DIR`/DB
    fixture per the isolation convention (`ReviewBriefTest`'s pattern). Fixture:
    a `memory/*.md` bullet that names/links a file (reuse the T11 governance
    fixture's exponential-backoff rule for `src/retry.py`); assert the governed
    path comes back under `results` with its hit (`topic`/`num`/`via`) and an
    ungoverned path returns `{"results": [], ...}`. This runs in CI's
    `unittest discover`.
  - **Subprocess smoke:** add a `decisions_for` line to `tests/test_bridge.py`
    (manual, matching the file's existing style).

#### P5.2 — plugin: pure helpers (`lib.mjs`)

New helpers in `.opencode/plugins/semantic-memory/lib.mjs` (+ declarations in
`lib.d.mts`), fully testable in `tests/plugin/lib.test.mjs` (node:test):

- `editedPaths(toolName, input, projectDir?)` → an array of project-relative
  paths (empty for a non-write tool or an unparseable patch). Field names
  confirmed 2026-12-07 (Verifications #1): for `edit`/`write` read
  `input.filePath ?? input.path ?? input.file_path` (the shipped schema is
  `filePath`, described absolute; a newer core variant uses `path`) and return
  `[p]`. If the value is absolute, relativize it against `projectDir` (the
  session's project directory from the existing `directoryOf` resolution) — the
  index and `decisions_for` work in project-relative paths; if it is already
  relative, keep it. For `apply_patch`: read `input.patchText` and parse the
  `*** Update File: <path>` / `*** Add File: <path>` / `*** Delete File: <path>`
  headers (paths there are already project-relative), returning **all** parsed
  paths, deduped — multi-file patches are in scope now (user decision
  2026-12-07); `[]` when no header is found. (`*** Move to:` renames are an edge
  case — alert on the post-rename path.) Any other tool → `[]`. Pure and
  synchronous; `projectDir` is passed in so the helper stays testable.
  Downstream caps still apply: the bridge caps at 10 paths, the alert at 3 files.
- `formatDriftAlert(results)` → the `<drift-alert>` block string (`results` =
  the bridge `decisions_for` response's `results` list). Bounded: ≤ 3
  files, ≤ 3 decisions per file, bullet text truncated (~200 chars). Carries the
  boundary line. Concrete shape (T11 fixture):

  ```
  <drift-alert>
  Your edit touched governed code. Recorded decisions for the file(s) you
  changed — check your edit honors them:
  - src/retry.py — #decisions:3 (link): Retry with exponential backoff (base
    1s, cap 30s, jitter); never a fixed sleep.
  This is a nudge, not a block. Superseded/archived decisions never govern.
  Full picture: decisions_for(path="src/retry.py") or review_brief(paths=[...]).
  </drift-alert>
  ```

- `driftKey(window, scope, path, topic, num)` → the dedup key string. `scope` is
  the sessionID (for the `session` window), the per-turn counter (for `turn`), or
  the callID (for `edit`, which skips dedup entirely); folding the window scope
  into the key is what makes each `driftDedup` value behave differently (P5.3).
- (Optional) `capResults(results, {maxFiles, maxDecisions})` → the bounded
  structure, if not folded into `formatDriftAlert`.

These are pure, so they get real Node tests; the hook wiring in `index.ts` stays
thin (the existing coverage split: `bridges.mjs` + `lib.mjs` are tested, hook
wiring is not — see Non-goals).

Design input from the gate fix (2026-12-07): consider moving `formatDriftAlert`
to the bridge side (the drift query already crosses the bridge) to shrink the
tested JS surface; decide at implementation time — the `bridges.mjs` registry
tests stay JS either way, so this reduces but does not eliminate the runner.

#### P5.3 — plugin: hook wiring + config (`index.ts`)

- New options, both read in `setup` alongside `inject`/`distill`:
  `driftAlerts?: boolean`, default `true` (`options.driftAlerts === false`
  disables), and `driftDedup?: "session" | "turn" | "edit"`, default `"turn"`
  (an unknown value falls back to `"turn"`).
- **`execute.after` hook (extend the existing reindex hook — the only tool hook
  touched).** Verified 2026-12-07 that this event carries `event.input`, so no
  `execute.before` hook and no FIFO. Inside the existing hook (which already
  gates on `writeTools.includes(name)` and `status === "completed"` and already
  calls `reindex`): if `driftAlerts`, resolve the session's project directory
  (the same `directoryOf`/`memoryFor` resolution), read the edited path(s) with
  `editedPaths(name, event.input ?? event.args, projectDir)`; if there are
  paths, `call("decisions_for", { paths })` (can run alongside the `reindex`
  call); if any file is governed, `formatDriftAlert` the result, dedup against
  the session's already-alerted keys (window per `driftDedup`, below), and store
  the block in a per-session alert map.
- **`context` hook (extend the existing one):** after the `<memory>` push, if the
  alert map holds an entry for the session, `event.system.push({ type: "text",
  text: alert })`, then delete it (one-shot).
- **Dedup (window per `driftDedup`, default `turn`).** A per-session notified set
  (the `admit` precedent) stores `driftKey(window, scope, path, topic, num)`:
  - `session` — scope is the sessionID, so a file+decision nudges once per
    session;
  - `turn` — scope is a per-session turn counter incremented by the existing
    `prompt` hook (which fires once per user turn), so a file+decision nudges
    once per turn and re-nudges on a later turn;
  - `edit` — no dedup: every edit to governed code nudges.
  The notified set is bounded/LRU-evicted like `admitted` (512). The exact turn
  boundary (the `prompt`-hook counter) is confirmed by the manual end-to-end run.
- Reuse the existing `memoryFor`/`call` closure, so the `decisions_for` query is
  scoped to the session's own project like every other bridge call.
- `log(...)` debug lines for the drift query and injection, matching the existing
  `recall`/`inject` logging (visible under `SEMANTIC_MEMORY_DEBUG=1`).

### Considered and rejected

- **Stored `fact_file` table (persisted governance).** Rejected — see the
  resolved carried-over question: query-time is correct (file moves) and cheap
  enough; a table is premature and reintroduces stale-on-move links.
- **Default OFF (opt-in).** Rejected as the default, but kept as a one-line flip
  if the conservative-defaults precedent is preferred. `distill`/`captureChat`
  default off because they add *cost* (auxiliary LLM calls, resending session
  context) and *noise* (writing raw user turns) of opt-in value. The drift alert
  is the opposite: high-value (the proactive core of goal 2), low-cost (no LLM
  call), and *inherently bounded* — it fires only when editing a file that
  actually has recorded decisions, deduped, one-shot, capped 3×3. A project with
  few governed files barely sees it; a heavily governed project sees it exactly
  when the nudge is wanted. Hence default ON with a clean `driftAlerts: false`
  escape hatch.
- **Blocking enforcement / auto-revert / auto-fix.** Rejected: the alert is a
  nudge. Blocking an edit or reverting code is a different, much larger and
  riskier feature, and cuts against the "decisions are recorded and surfaced,
  not enforced by the tool" culture.
- **`execute.before` capture + per-session FIFO (the earlier assumption).**
  Superseded by Verifications #2: the V2 `execute.after` event carries
  `event.input` directly, so the two-hook capture/correlation machinery is
  unnecessary. `execute.after` alone is the design. Kept here as the documented
  fallback only if a future OpenCode version drops `input` from `after` (then
  capture in `execute.before` keyed by `event.id`).
- **A distinct bridge command name (`governed`).** Rejected in favour of reusing
  `decisions_for` (user decision 2026-12-07) for name consistency with the MCP
  tool and `search.decisions_for`. The bridge command is the batch (`paths`
  list) variant; the MCP tool keeps its single `path`/`symbol` shape, so the
  shared name does not imply a shared signature.
- **Fold governance into the `reindex` response.** Rejected: it couples a heavy
  full-tree call (30 s timeout) with a light targeted query (10 s). Separate
  commands keep timeouts and semantics clean; two cheap round-trips per edit is
  fine.
- **An MCP-surface drift command (a 21st tool).** Rejected: the drift alert is
  inherently edit-time and plugin-driven; the MCP surface already has
  `decisions_for`/`review_brief` for on-demand queries. A tool would duplicate
  and muddy the surface. Tool count stays 20.
- **Symbol-level alerts.** Rejected for this phase: path-level is the nudge's
  granularity; symbol resolution adds code-index coupling for marginal value.
  `decisions_for(symbol=...)` remains the on-demand tool for symbol-level
  questions.

### Acceptance criteria

- Editing a file with a recorded decision (fixture: `src/retry.py` governed by
  the exponential-backoff rule) injects a `<drift-alert>` system block on the
  agent's next turn, citing the decision (`#topic:num`, `via`, truncated text)
  and the boundary line.
- Editing an ungoverned file injects nothing (silent).
- Re-editing the same governed file does not re-alert *within the dedup window*
  (default `turn`: once per turn, re-nudges on a later turn); `session`
  suppresses for the whole session, `edit` re-alerts on every edit; editing a
  *different* governed file always alerts.
- The alert is one-shot: injected once per edit, then cleared from the map.
- Bounds hold: ≤ 3 files, ≤ 3 decisions per file, truncated text. `editedPaths`
  returns one path for edit/write and one-or-more for apply_patch (multi-file
  patches included); the bridge caps at 10 paths and the alert at 3 governed
  files, so a 12-path batch checks at most 10 and alerts on at most 3.
- `driftAlerts: false` disables everything (no `decisions_for` query, no
  injection); `driftDedup` selects the window (default `turn`, unknown → `turn`).
- The bridge `decisions_for` command returns per-file decisions for governed
  paths and an empty `results` list for ungoverned; the in-process unit test and
  the subprocess smoke pass.
- `node --test tests/plugin` passes with the new lib helpers (including
  multi-file `editedPaths` and the window-aware `driftKey`); `unittest discover`
  passes with the new `decisions_for` bridge test; ruff clean; the bench gates
  are unchanged (no ranking/tool change).
- Owed records updated: README (bridge command list, `tool.execute.after`
  description, a drift-alert paragraph, the `driftAlerts` and `driftDedup`
  options), CHANGELOG (Unreleased), `memory/plugin.md` facts, `lib.d.mts` types.

### Verifications (resolved 2026-12-07, before implementation)

All three were run against the OpenCode source and this repo's code, ahead of
implementation. Evidence and consequences:

1. **Tool-input field names — resolved.** From `packages/opencode/src/tool/*.ts`
   (anomalyco/opencode) and the v1.18.34 source map:
   - `edit` → `Tool.define("edit", { parameters: z.object({ filePath, oldString,
     newString, replaceAll? }) })`. Field is **`filePath`**.
   - `write` → `Tool.define("write", { parameters: z.object({ content, filePath })
     })`. Field is **`filePath`**.
   - `apply_patch` → `Parameters = Schema.Struct({ patchText })`. Field is
     **`patchText`**; the registered tool id is **`apply_patch`** (issue #19941
     confirms the docs' "patch" is a docs bug — the source registers
     `apply_patch`), so the plugin's `WRITE_TOOLS` id is correct.
   - **New finding:** edit/write describe `filePath` as *absolute* ("must be
     absolute, not relative"), and the tool resolves a relative value against
     `Instance.directory` anyway. The index reports **project-relative** paths,
     and `decisions_for` normalizes with `lstrip("/")`/`./`-strip. So
     `editedPath` must relativize an absolute `filePath` against the session's
     project directory (the same `directoryOf`/`memoryFor` resolution the bridge
     is scoped to). apply_patch `patchText` headers are already project-relative
     (`*** Update File: src/app.py`), so no relativization there. Read
     defensively: `filePath ?? path ?? file_path` (a newer core variant uses
     `path`), so a field rename across versions degrades gracefully.
2. **Hook correlation / does `execute.after` carry input — resolved, and it
     changes the design.** From `packages/core/src/tool.ts` (the V2 tool runner),
     the V2 `execute.after` event is built as
     `{ tool, info, codemode, sessionID, agent, messageID, id, input, status,
     result | error }` — i.e. **`execute.after` carries `input`** (and `id` =
     callID, `messageID`, `sessionID`, `agent`). `execute.before` carries the
     same `input`/`id`/`messageID`. Consequence: **the `execute.before` hook and
     the per-session FIFO this plan assumed are unnecessary.** The drift alert
     can be computed entirely inside the *existing* `execute.after` hook (which
     already fires for `edit`/`write`/`apply_patch` and already gates on
     `status === "completed"`): read `event.input ?? event.args` (V1 used `args`),
     extract the path, relativize, query `governed`. No before↔after correlation
     is needed because the path arrives on the same event. (The old "rejected:
     execute.after alone" rationale below is superseded — see Considered and
     rejected.) The existing plugin already reads `event.tool`/`event.status`/
     `event.sessionID` off `execute.after` and works on the installed v2.4.4, so
     `input` on the same event object is expected; the manual end-to-end run is
     the final confirmation. Fallback if a future version drops `input` from
     `after`: capture in `execute.before` keyed by `event.id`.
3. **Path-route independence — resolved.** `search.decisions_for`
   (`semantic_memory/search.py:533–551`): the path route normalizes the path and
   iterates the `fact` table calling `_governs(con, text, targets, quals)` — pure
   fact-text/link matching over `fact`/`fact_links`. The code index
   (`symbol_by_name`) is touched **only** by the symbol route (line 538), which
   the drift alert does not use. So path-route governance needs **no** code-index
   freshness; `reindex` running first in the same hook is incidental, not a
   dependency.

### Non-goals (deferred)

- Invariant tagging ("must never" vs soft preferences) — still deferred
  (bullet-convention change; its own phase).
- CLI `review --diff` and diff parsing — deferred (P4.3 scope).
- FTS stemming and F5 per-subquestion coverage — deferred (infrastructure).
- Enforcement: blocking edits, auto-revert, auto-fix — out of scope (nudge only).
- Symbol-level drift alerts — path-level only this phase.
- A Node test harness for hook wiring — wiring stays thin and is verified via the
  bridge smoke + manual run; only pure helpers (`lib.mjs`) get Node tests,
  matching the existing coverage split.
- Any MCP tool-surface change (tool count stays 20).

### Implementation order

0. **Gate fix** (section above; independent of P5) — the one-line fake-clock
   fix in `tests/plugin/bridges.test.mjs` + the conditional local runner (loud
   `SKIP` when no JS runtime). Lands first so P5's gates run honestly.
   **Done 2026-12-08** — see the gate-fix execution note.
1. **P5.1** — bridge `decisions_for` command + handler + in-process unit test +
   subprocess smoke → gates.
2. **P5.2** — `lib.mjs` helpers (`editedPaths`, `formatDriftAlert`, `driftKey`) +
   `lib.d.mts` + `lib.test.mjs` → `node --test tests/plugin`.
3. **P5.3** — `index.ts`: extend the existing `execute.after` hook (path extract
   + relativize + `decisions_for` query + windowed dedup + stash) and the
   `context` hook (inject), plus the `driftAlerts` and `driftDedup` options and
   debug logging. No new tool hook.
4. **Records** — README, CHANGELOG, `memory/plugin.md`, PLAN execution note.
5. **Full gates** + local commit (do not push unless asked).

*(The planned spike — the three open verifications — was run 2026-12-07 ahead of
implementation; see Verifications. It removed the `execute.before` hook and FIFO
from the design.)*

### Gates and verification

```bash
.venv/bin/ruff check .
.venv/bin/python -m unittest discover -s tests -p "test_*.py"   # incl. the new decisions_for bridge test
.venv/bin/python tests/test_bridge.py                           # subprocess smoke (extended)
.venv/bin/python -m unittest bench.test_quality bench.test_greptasks
# no-embeddings fallback sim (per bench/usefulness.md repro steps)
.venv/bin/python bench/usefulness_stale.py                      # T4 driver, must print PASS
# plugin tests via the gate-fix conditional runner (node/bun if present, loud
# SKIP otherwise); CI's plugin job remains the guarantee
tests/plugin/run.sh
```

- No MCP-surface/ranking change → a full usefulness re-run is **not required**
  (the drift alert is plugin-surface; the usefulness tasks are MCP-surface). The
  hard gates (`test_quality`/`test_greptasks`) + the plugin tests are the
  relevant verification. Baselines to hold: ruff clean; 240+ unit OK (plus the
  new `decisions_for` bridge test); bench facts 0.875/0.875/0.875, decisions 1.0/1.0 (mrr
  0.833), code 1.0/1.0/0.972; fallback sim 30 skips (29 core + the Windows-only
  uninstall test); plugin tests green (18/18 as of the 2026-12-08 gate-fix
  step 0; the pre-existing sweep failure it repaired is documented in the
  gate-fix section).
- Manual end-to-end (once): attach the plugin to a fixture root with a governed
  file, edit it, confirm the `<drift-alert>` block appears on the next turn; edit
  an ungoverned file, confirm silence; edit the governed file twice within one
  turn and confirm a single nudge, then again on a later turn and confirm it
  re-nudges (the default `turn` window); set `driftDedup: "session"` / `"edit"`
  and confirm the cadence changes; set `driftAlerts: false`, confirm nothing.

### Records owed

- `README.md`: the bridge command list (~line 33, add `decisions_for`); the
  `tool.execute.after` bullet (~line 312, mention the drift alert); a drift-alert
  paragraph + the `driftAlerts` and `driftDedup` options in the options jsonc
  block (~line 342+). Tool count stays 20 (no new MCP tool).
- `CHANGELOG.md`: an Unreleased bullet (top — newest first).
- `memory/plugin.md`: facts — note the convention change of 2026-12-07:
  `memory/` is now tracked by git (the decision stream is shared across
  developers and machines; the 2026-12-02 local-only rule in
  `memory/commit.md` is superseded). Record: the drift-alert design, the
  default-ON rationale, the `driftDedup` window (default `turn`), the bridge
  `decisions_for` batch command, the path-capture strategy (absolute `filePath`
  → relativize; multi-file apply_patch) and its caveat.
- `PLAN.md`: this plan; an execution note appended when shipped.
- `.opencode/plugins/semantic-memory/lib.d.mts`: the new helper declarations.
- Tests: the in-process `decisions_for` bridge test (collected module) + the
  `decisions_for` line in `tests/test_bridge.py` + `tests/plugin/lib.test.mjs`
  additions (multi-file `editedPaths`, window-aware `driftKey`).
- Gate fix (step 0): CHANGELOG (Unreleased) bullet + a `memory/plugin.md`
  fact — the finding, the decision (no local nodejs; CI enforces; conditional
  local gate), and the broken-since-birth detail (`3563f01`, `8d36667`).
  **Done 2026-12-08** — see the gate-fix execution note.

### Starting state

Working tree clean at `8a4c84b` (memory/ tracking shipped 2026-12-07); `main`
is 6 ahead of `origin/main`, intentionally unpushed. The gate-fix section above
records the node plugin-test finding; its fix landed 2026-12-08 as step 0 of
the implementation order (execution note in the gate-fix section). Baselines
per the gates above.

### Execution note (2026-12-08)

P5 shipped in one pass over the implementation order (steps 1–5). Landed:
**P5.1** — bridge `decisions_for` batch command (`DECISIONS_FOR_MAX_PATHS` 10,
`DECISIONS_FOR_HIT_CAP` 3, mirroring the review caps; paths normalized exactly
like `search.decisions_for`; miss = silence, `checked` reports the post-cap
count) + `BridgeDecisionsForTest` (4 in-process cases, the T11
exponential-backoff/`src/retry.py` fixture) + the `tests/test_bridge.py`
smoke lines. **P5.2** — `editedPaths`, `formatDriftAlert`, `driftKey` in
`lib.mjs` (plus the private `relativize` helper — no `node:path`, lib.mjs
stays pure) with `lib.d.mts` declarations and 5 `lib.test.mjs` cases.
**P5.3** — `driftAlerts` (default ON) / `driftDedup` (default `"turn"`,
unknown falls back) options; the existing `execute.after` hook extended with a
sequential reindex → `driftAfter` (the plan's "can run alongside" is honored
as sequential — reindex first keeps the index fresh, then one batch query);
the `context` hook pushes every queued block after `<memory>` and deletes;
the `prompt` hook increments the per-session turn counter (gated on
`driftAlerts` + `turn`).

Implementation-time decisions beyond the plan's letter (all recorded in
`memory/plugin.md`): `formatDriftAlert` stays in `lib.mjs`, not the bridge
(resolves P5.2's open input); the per-session stash is an **array** of blocks,
not "the block" — parallel tool calls in one agent step each push, and the
context hook drains all of them, so a concurrent stash cannot overwrite a
queued nudge; drift dedup uses its own 512-entry LRU (`driftNotified`, the
`admit` precedent) separate from the recall `admitted` set; an absolute path
outside the project stays absolute and simply misses (caveat recorded).

Gates at ship time: ruff clean; unit 248 OK (skipped=1 — 244 baseline + the
4 new bridge cases); bridge smoke OK; bench 17 OK; no-embeddings fallback sim
(`PYTHONPATH=/tmp/opencode/nots`) 248 OK (skipped=30 — the expected 29 core +
the Windows-only uninstall test); T4 driver `verdict: PASS`; plugin tests
23/23 on node v20.19.0 **and** v22.12.0 (18 baseline + 5 new). Records: README
(bridge command list, `tool.execute.after` bullet, options block + paragraph),
CHANGELOG Unreleased bullet, `memory/plugin.md` (path-capture strategy +
caveat, implementation notes; the five locked-decision facts predate the
code), `lib.d.mts`, this note. `memory/commit.md` already carries the
2026-12-07 supersession of the local-only rule — nothing owed there. Tool
count stays 20; no push (per the repo rhythm, unless asked).

### Manual end-to-end (2026-12-08 — done)

Run against OpenCode v2.4.4 with a fixture root (`memory/governance.md`
governing `src/app.py` and `src/limits.py`, `src/plain.py` ungoverned), the
plugin attached explicitly from a project config (options: `python`, `debug`,
`logFile`, the window under test), driven through a persistent
`opencode serve` + `opencode run --server --session` so several user turns
share one plugin instance. Results — all green:

- governed edit → `drift alert queued for: <sid> ["src/app.py"]` →
  `drift alert → system: 1` (the block rides the next model call);
- two edits in one turn (turn window) → one nudge +
  `drift: deduped in window turn`;
- second turn in the same process → re-nudge (the turn counter moved the
  scope; the session-window server deduped the same sequence instead, and
  `driftDedup:"edit"` nudged twice for the same turn — the cadence changes
  per window exactly as designed);
- ungoverned file → `drift: ungoverned 1 path(s)`, no queue;
- `driftAlerts:false` → zero drift lines while recall/inject continue;
- the model's own reply in the `edit`-window run referenced the governance
  decision — the nudge reaches model behaviour, not just the logs.

One finding, recorded in `memory/plugin.md` and **not** fixed here: v2.4.4
renamed `apply_patch` to `patch` (migration message in the binary; input
field still `patchText`) and edit/write now take `path` over `filePath` —
the `editedPaths` fallback chain covers the latter, but `WRITE_TOOLS`/
`reindexTools` still list `apply_patch`, so a `patch`-named call would trigger
neither reindex nor drift. The fixture agent did not expose the tool (the
model truthfully reported its absence and used `edit`), so the live event
shape is unverified; the gap predates P5. Follow-up needs its own pass.

Follow-up pass (2026-12-08 — done): `WRITE_TOOLS` and `editedPaths` accept
both names; live-verified on v2.4.4 by aliasing the local backend under a
`gpt-` model id — the exposure predicate keys on the model id (the core hides
`patch` for non-GPT-family models and hides `edit`/`write` for GPT-family
ones) and the backend ignores the requested name, so the alias forces
exposure. The live event carries `tool: "patch"` with input exactly
`{patchText}`, and the alert queued as designed; edit/write input arrives as
`path` (fallback already covered it). See CHANGELOG and `memory/plugin.md`.