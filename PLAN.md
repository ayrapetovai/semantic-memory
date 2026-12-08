# Semantic-memory MCP — plan

## P6 — CLI `review --diff` and diff parsing (planned 2026-12-08 — not implemented)

### Purpose and provenance

The project goal, restated 2026-12-07: provide a search mechanism for LLMs
that helps (1) refactor code, (2) validate code sanity against the recorded
behavioral decisions, and (3) improve code review. P4 delivered the machinery
for leg (3) — `review_brief` (the 20th tool): per file, symbols with
signatures, callers split tests vs source, the decisions governing the path,
and index freshness. But it requires the caller to **pass the touched paths
explicitly** — the tool description says so ("paths you touched (from git);
diff parsing is not done", `mcp_server.py:162`) and the README repeats it
("diff parsing is out of scope"). Today a reviewer must run `git diff
--name-only` themselves and hand the list over.

P6 closes that ergonomics gap: a CLI `review` command that takes a git diff
(via `--diff FILE` or stdin), extracts the touched files, and prints the
existing review brief for them. It is pure composition over shipped machinery
— the precedent is `recall`, which shipped precisely as a composition tool —
plus one new pure module: the diff parser.

This item has sat in the deferred register since the P4 plan (`cce129d`:
"Deferred by decision, not oversight: … CLI `review --diff` (diff parsing)")
and through PLAN.md's non-goals. It is the cheapest item on that list: no
retrieval logic, no tool-surface change, no plugin change.

### Design decisions (locked)

1. **CLI only — no new MCP tool, no tool-surface change.** The 20-tool count
   stays (a standing non-goal). `review --diff` reuses `review_brief` through
   `mcp_server.call_tool(con, "review_brief", {"paths": …})`
   (`mcp_server.py:1319`), so the 10-path cap (`REVIEW_MAX_PATHS`), the
   per-file decision cap (`REVIEW_DECISION_CAP`), path safety
   (`config.safe_path`), the test-vs-source caller split, and the freshness
   report are all inherited verbatim — no cap drift, no second formatter. The
   MCP tool description's "diff parsing is not done" stays accurate (the MCP
   caller still passes paths) and its test
   (`tests/test_semantic_memory.py:1534`) stays green untouched.

2. **Diff source: file or stdin, no git invocation.** `--diff FILE` reads the
   file; `--diff -` or an omitted `--diff` reads stdin, so the canonical use
   is `git diff | python -m semantic_memory.cli review` (or `git diff HEAD~3
   | … review`). The core stays runnable and testable without git on PATH.
   Shelling out is not unprecedented (`codeindex._git_head`, `codeindex.py:115`,
   graceful with a 2 s timeout) but it is reserved for HEAD stamping; adding a
   git dependency to the review path buys nothing the pipeline does not.

3. **Git unified-diff grammar only.** Recognized: `diff --git a/X b/Y`
   headers, `--- a/X` / `+++ b/Y` sides, `new file mode`, `deleted file`,
   `rename from` / `rename to`, `Binary files … differ`, `/dev/null` sides,
   and `old/new mode` lines. The OpenCode patch grammar (`*** Update File:`,
   the plugin's `lib.mjs` territory) is a different consumer in a different
   language and stays out of scope (see Non-goals).

4. **Per-file path extraction, one record per `diff --git` header.** Split the
   diff on `diff --git` lines; within each record: path = the `+++` target
   (when it is not `/dev/null`), else `rename to`, else the header's `b/`
   side (covers binary and mode-only changes, which have no `+++` line).
   `+++ /dev/null` marks a deletion: the file is **skipped** (nothing on disk
   to brief) but counted. Renames brief the **post-rename** path — the same
   convention the P5 drift alerts use for `*** Move to:`. `a/` and `b/`
   prefixes are stripped; output is project-relative POSIX.

5. **Delegation, with a cwd-root caveat made explicit.** `_h_review_brief`
   validates paths against `mcp_server.root()` (= `os.getcwd()`), while the
   CLI's `--root` / `SEMANTIC_MEMORY_ROOT` connect a *different* index DB.
   Those two disagree under `--root`, so `review` is **cwd-rooted like
   `serve`**: if `--root` is given and resolves to something other than the
   cwd, the command errors with a clear message instead of half-honoring it.
   (Verified before planning: `_h_review_brief`'s `safe_path(root(), p)`
   check vs `cli.main`'s `db.connect(config.db_path(rt))`.)

6. **`review` joins the facts-rebuild tuple.** `cli.main` rebuilds
   `memory/*.md` into the fact table for `("facts", "recall", "lint",
   "stats")` (`cli.py:93`) so a stale DB never answers "no facts".
   `review_brief` reads decisions from that table, so `"review"` joins the
   tuple — a reviewer who just edited `memory/*.md` must not get
   "decisions: none recorded" from a stale DB.

7. **New pure module `semantic_memory/diffparse.py`.** One public function,
   `touched_paths(diff_text)`, returning the ordered path list plus the
   skipped-deleted / skipped-binary counts and any parse notes. No I/O inside
   (the CLI reads the file or stdin, UTF-8 with `errors="replace"` — the
   defensive posture the plugin takes on patch headers); pure functions get
   Node/pytest-style unit tests per the repo's coverage split.

8. **Output and exit codes.** One summary line, then the `review_brief` text
   verbatim: `review --diff: N file(s) touched, D deleted and B binary
   skipped`. Empty diff (no file records) → `review --diff: no files touched`,
   exit 0. Errors (missing `--diff` file, empty stdin on a TTY) → message on
   stderr, exit 1, matching the CLI's existing convention (`index` returns 1
   on a bad path). The ">10 paths" omission note is `review_brief`'s own
   "(N more omitted, max 10 per call)" — not re-implemented.

### Considered and rejected

- **A `--git` flag that shells out to `git diff` itself.** Rejected: the
  pipeline covers it, and the core stays git-free on this path (decision 2).
- **Parsing the OpenCode patch grammar too** (`*** Update File:`), so one
  command covers git diffs and agent patches. Rejected for P6: the grammar
  lives in `lib.mjs` (JS, plugin-side), sharing it means either duplicating
  the parser or routing through the bridge; the consumer (a human reviewer in
  a terminal) does not produce agent patches. Candidate if a real need shows.
- **A `review_brief` parameter (`paths_from_diff`)** instead of a CLI command.
  Rejected: it changes the MCP tool surface (standing non-goal) and pushes
  diff parsing into the server, where no MCP caller has a diff to hand.
- **Excluding deletions silently.** Rejected: a deletion can still violate a
  recorded decision ("never remove the rate limiter"), and the summary line
   makes the skip visible without briefing a file that is not on disk. The
   compliance check on a deletion remains a follow-up question for the
   decision stream, not P6 scope.
- **Reusing the plugin's patch-header parsing via the bridge.** Rejected: the
  bridge is the plugin→Python edge for hooks; a CLI command has no business
  through it.

### Acceptance criteria

1. `git diff | python -m semantic_memory.cli review` prints, for each touched
   file: symbols + signatures, callers split tests vs source, governing
   decisions, freshness — identical in shape to calling `review_brief` with
   the same paths (the delegation is verbatim).
2. A rename in the diff briefs the post-rename path; a deleted file is
   counted in the summary and never briefed; a binary change is counted and
   never briefed.
3. More than 10 touched paths → the brief covers the first 10 and `review_brief`'s
   own omission note appears; the summary line still reports the true total.
4. `review --diff -` reads stdin; an omitted `--diff` reads stdin; stdin that
   is a TTY with no piped input → clear error, exit 1. A missing `--diff`
   file → error, exit 1. An empty diff → "no files touched", exit 0.
5. `review --root <other>` → clear error (decision 5), not a silent cwd/DB split.
6. Unit tests in `tests/test_diffparse.py` cover: add, modify, rename
   (content + pure), delete (`/dev/null`), binary, mode-only, empty diff,
   multiple files, `a/`/`b/` stripping. CLI integration tests in
   `tests/test_cli.py` (existing `CliTest` pattern: tmp root, env-isolated
   `SEMANTIC_MEMORY_MEMORY_DIR` / `SEMANTIC_MEMORY_DB` /
   `SEMANTIC_MEMORY_INDEX_DIR`, subprocess run) cover criteria 1–5 end to end,
   including a governed file whose decision must appear.
7. Every new test fails before the change and passes after; `ruff check`
   clean; the existing CLI and `review_brief` test suites stay green (the
   tool-description test at `tests/test_semantic_memory.py:1534` untouched).

### Non-goals (deferred)

- The OpenCode patch grammar (`*** Update File:`) in the CLI — different
  consumer, different language; candidate only on a real need.
- Compliance verdicts on **deleted** files (a decision governing a removed
  path) — P6 skips deletions; the question belongs to the decision stream's
  supersession rules, not to path extraction.
- Quoted non-ASCII paths (`core.quotePath`): best-effort unquoting is fine;
  byte-exact handling is not. Recorded as a known limitation in the README.
- Any MCP tool-surface change; any plugin change; any change to `review_brief`
  itself (caps, sections, wording all stay).
- A `--staged` / `--cached` convenience — `git diff --cached | review` covers it.

### Implementation order

1. `semantic_memory/diffparse.py` + `tests/test_diffparse.py` (tests first,
   fail, then implement).
2. `cli.py`: usage-docstring line, `--diff` argument, the `review` branch in
   `main()` (summary line → `call_tool` → print; cwd-root check; rebuild
   tuple).
3. `tests/test_cli.py` integration cases (criteria 1–5).
4. Records: README, CHANGELOG, `memory/` decision-stream facts, and remove
   the "CLI `review --diff`" line from the deferred register below (done in
   this same edit).

### Gates and verification

- `.venv/bin/python -m pytest tests/test_diffparse.py tests/test_cli.py
  tests/test_semantic_memory.py` — new and existing suites green.
- `ruff check .` clean.
- Manual end-to-end on this repo: `git show <some-commit> --format= | …` (or
  a saved diff fixture) piped into `review`, checking a governed file
  (`semantic_memory/config.py` or a `memory/`-governed path) comes back with
  its decision; a fixture diff with a rename, a deletion, and a binary line
  checks the summary counts.
- No embeddings required: the brief's fact side is FTS; `review` works
  `--no-embed`-style without the ONNX cache (same as the CLI's other
  fact-reading commands).

### Records owed

- **README.md**: the `review_brief` paragraph — note that the CLI now parses
  diffs (`semantic-memory review --diff`), while the MCP tool still takes
  explicit paths; mention the quoted-path limitation.
- **CHANGELOG.md**: Unreleased entry (feature).
- **`memory/`**: decision-stream facts for the grammar scope (git unified
  diff only), the deletion-skip rule, and the cwd-root decision — the repo
  tracks `memory/` in git (commit.md, 2026-12-07).
- **PLAN.md**: the deferred-register line for this item is removed as part
  of this plan's own edit (it moves from "deferred" to "planned").

---

## Deferred register (carried over)

Live proposals, deferred by decision — not outstanding work:

- Invariant tagging ("must never" vs soft preferences) — bullet-convention
  change; its own phase. Design intentionally on hold until a compliance or
  drift run shows it needs a class distinction.
- FTS stemming and F5 per-subquestion coverage — infrastructure. F5 is the
  one substantive candidate: the usefulness T9 compound query has missed
  `#measurement:8` four runs straight on the grown corpus (the narrowed
  second call recovers it each time); worth doing if the two-call budget ever
  becomes a real cost. Findings register: `bench/usefulness.md`.
- Enforcement: blocking edits, auto-revert, auto-fix — out of scope (nudge
  only; P5 shipped path-level drift alerts as the nudge).
- Symbol-level drift alerts — path-level only (P5 scope decision).
- A Node test harness for hook wiring — wiring stays thin; bridge smoke +
  manual run cover it; only pure helpers (`lib.mjs`) get Node tests.
- Any MCP tool-surface change — tool count stays 20.

## Closed (records preserved elsewhere)

- **Gate fix: the node plugin test** — decided 2026-12-07, implemented
  2026-12-08 (`84971b3`). Plan, alternatives and execution note: git history
  at `482fcc8`; outcome in CHANGELOG.md and `memory/plugin.md`.
- **P5 — drift alerts on edit** — planned 2026-12-07, implemented 2026-12-08
  (`b62120b`, plus the `patch`-rename follow-up `482fcc8`). Full plan, locked
  decisions, E2E matrix and execution notes: git history at `482fcc8`;
  outcome in CHANGELOG.md and `memory/plugin.md`.
- **FIX_BUGS_PLAN.md** (Phases 0–6) — all implemented per its own status
  note; its two deliberate deviations (`MIN_VECTOR_SIM` 0.45, sqlite-vec ANN
  unwired) are recorded there and in `memory/measurement.md`.