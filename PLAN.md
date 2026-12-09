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

## P7 — FTS stemming + F5 per-subquestion coverage (planned 2026-12-09 — not implemented)

### Purpose and provenance

Two retrieval-infrastructure items deferred by decision in the P4 plan
(`cce129d`) and carried in PLAN.md's deferred register. They attack the same
weakness — prose questions vs. exact-token matching — at two layers, and the
evidence trail for both is already in the records:

- **FTS stemming (the matching layer).** Both FTS tables are SQLite FTS5 with
  `tokenize='unicode61 remove_diacritics 2'` (`db.py:35-49`) — exact token
  matching, no morphology. P3.1's companion rule (an FTS-only hit must share
  ≥2 content tokens once the query carries ≥4) was implemented, passed all
  gates, then **dropped**: without stemming, a prose question shares exactly
  one token form with its answer ("floors"/"floor") and the rule dropped
  legitimate hits (`search.py:28-31`, `memory/semantic-memory.md:25`). The
  Q-B trade-off (facts bench 0.9375 → 0.875) lost the "secret redaction
  before write" FTS bridge the same way ("secret"/"redaction" ≠
  "secrets"/"redacted"); the run log's verdict: *"the real fix is FTS
  analysis/stemming, not stopword tuning"* (`bench/usefulness.md:293`).
- **F5 per-subquestion coverage (the allocation layer).** A compound query
  ("Who calls search_facts, **and** why did we keep the relevance floors?")
  shares one facts ranking across its halves; as the corpus grew, the "why"
  answer `#measurement:8` ("Recall floor: keep `MIN_VECTOR_SIM` at 0.45")
  slid to rank 6 — one below the default k=5. The task's narrowed second call
  ("why did we keep the relevance floors") recovers it at rank 2-3 every
  time. Observed **four runs in a row** (P3.1, P4.2, P4.3, P5) on the grown
  real-repo corpus; A/B-proven independent of stopword filtering (identical
  ranking with filtering on vs. off; the fact's vector similarity is 0.0985,
  nowhere near `MIN_VECTOR_SIM`). Finding F5's own design direction:
  *"per-subquestion coverage in recall/batch — one ranking cannot promise
  that both halves of a 'who X and why Y' question are represented"*
  (`bench/usefulness.md`, P3.1 re-run findings).

They are planned together because both change the fact retrieval path, both
are measured by the same bench gates, and the order matters: stemming
re-baselines the matching layer first, so the coverage change is measured on
the final ranking underneath.

### Verifications (resolved 2026-12-09, before planning)

1. **Porter works, and quotes stem too.** Probed in-memory on the bundled
   SQLite 3.54.1: `tokenize='porter unicode61 remove_diacritics 2'` matches
   query `floors` against indexed `floor` (unicode61: no match), and a
   **quoted** `"floors"` stems identically. That matters because the query
   path builds quoted-OR MATCH expressions (`search.py:108`:
   `' OR '.join('"%s"' % t ...)` ) — the existing MATCH construction benefits
   with **no query-side code change**; porter stems both sides symmetrically.
2. **unicode61 splits identifiers on underscores** (`bump_vecgen` matches as
   `bump` + `vecgen` fragments). Stemming the symbol table would therefore
   stem code-identifier fragments — and every documented loss is fact-side —
   so P7.1 touches `fact_fts` only.
3. **Migration is free.** `connect()` compares `meta.schema_version` and runs
   `_reset_schema` (drops + recreates every table in `_SCHEMA_TABLES`) on
   mismatch; `open_db` then rebuilds facts from `memory/*.md`
   (`mcp_server.py:332`, "incremental: embeddings only for changed topics")
   and re-scans code session-scoped. A `SCHEMA_VERSION` bump
   (`db.py:25`) is the whole migration — the index DB is disposable by design
   and the facts live in the tracked memory files.
4. **Stopword filtering is orthogonal** (`query_tokens` + `STOPWORDS`,
   `search.py:61`): it decides which tokens reach MATCH; porter changes how
   tokens are compared. Both stay; P3.1's shipped behavior is untouched.
5. **The `_fts_count` case-sensitivity quirk** (`useEmbed=false` path,
   recorded in `memory/semantic-memory.md`) stays explicitly out of scope —
   untouched here.

### Design decisions (locked)

**P7.1 — FTS stemming (fact side only)**

1. `fact_fts` switches to `tokenize='porter unicode61 remove_diacritics 2'`;
   `sym_fts` stays `unicode61`. Evidence: every documented loss is fact-side;
   code has exact-match paths that don't benefit (`callers`/`refs`/`symbol`/
   `text_search`, plus P3.4's exact-key hint); and verification 2 shows
   identifier fragments would be stemmed — a ranking risk with no documented
   benefit.
2. `SCHEMA_VERSION` "1" → "2"; the existing reset machinery is the migration
   (verification 3). No bespoke migration code, no data migration — facts
   rebuild from the tracked source of truth.
3. No query-side changes: quoted-OR MATCH already stems symmetrically
   (verification 1). `query_tokens`/`STOPWORDS` stay as shipped by P3.1.
4. **Order:** P7.1 ships and the bench re-baselines **before** P7.2 starts —
   coverage must be measured on the final matching layer. (Stemming alone may
   lift `#measurement:8` into the top-5 — "floors"→"floor" adds an FTS match
   — but P7.2 ships regardless: the corpus grows, and a coverage guarantee is
   the robust fix.)

**P7.2 — F5 per-subquestion coverage (fact query path)**

5. **Scope:** the fact query path shared by `facts_search` and `recall`'s
   fact side (the `_fts`/`_fts_count` callers, `search.py:574/580`). The
   documented failure is fact-side (T9's compound query hit `facts_search`;
   the callers half is a separate batch entry). Code side unchanged; batch
   benefits automatically — each batch entry's query goes through the same
   path.
6. **Conservative split:** a query splits only on explicit compound markers
   (", and " / " and " / "; " / ", ") **and** only when every resulting
   clause carries ≥2 content tokens after STOPWORDS filtering; capped at 3
   subqueries. Anything else — every single-clause query and every OOV
   question — takes today's single-query path untouched. The nonsense gate
   (T10) must not regress: splitting must never manufacture evidence.
7. **Coverage by interleave, budget-preserving:** round-robin over the
   per-subquery rankings (each ranked exactly as today), deduped, total
   capped at the caller's `k` — the output size never grows, so token cost
   keeps its current shape; each subquestion's best is guaranteed a slot
   whenever k ≥ subquery count (3 ≤ default 5). If k < subquery count,
   subqueries truncate to k. No model calls on the query path — the split is
   a deterministic string heuristic.
8. **Cost bound:** ≤3 extra FTS+vector passes over the fact corpus (hundreds
   of rows); warm-recall p95 re-measured, not assumed.

### Change

- `semantic_memory/db.py`: the `fact_fts` tokenizer string; `SCHEMA_VERSION`
  bump.
- `semantic_memory/search.py`: the subquery split + interleave composition in
  the fact query path (shared by `facts_search` and `recall`); a module
  constant for the marker table and the subquery cap.
- Tests: porter/migration unit tests + split/coverage unit tests + bench
  re-measurement (file placement follows the closest neighbour at
  implementation time; the repo mixes focused files like `test_like_filters.py`
  with the big suite).

### Acceptance criteria

1. **T9 one-shot:** the compound query returns `#measurement:8` in its top-k
   without a follow-up call (Mode B re-run; the rubric grades evidence — the
   call count stays within the task budget either way).
2. **Q-B recovery:** "secret redaction before write" regains its FTS bridge;
   facts bench recall/precision/MRR ≥ 0.9375 (the pre-P3.1 level) or a
   documented delta with a reason; gate 0.80 green throughout.
3. **Nonsense stays nonsense:** T10 returns miss guidance and 0 facts — the
   split never arms on an OOV question (pinned by a test: an OOV compound
   question behaves like its halves).
4. **Code side unchanged:** code bench numbers identical to the baseline
   (`sym_fts` untouched); any shared-gate shift documented, not silent.
5. **Migration:** a pre-built v1 DB opens under the new code → reset → facts
   searchable after `open_db` (pinned by a test that builds the old tokenizer
   string by hand).
6. **Tokenizer pinned:** a unit test asserts `floors` matches a fact
   containing `floor` in `fact_fts`, and that `sym_fts` tokenization of
   `bump_vecgen` behaves exactly as today.
7. **Budget:** warm-recall p95 re-measured on the bench (no silent
   regression); the interleave keeps the output size at k.
8. Every new test fails before its change and passes after; `ruff check`
   clean; the full unit suite green; Mode B re-run 11/11.

### Considered and rejected

- **Porter on `sym_fts` too.** Rejected: verification 2 — identifiers are
  already fragment-split, so stemming would merge distinct code tokens with
  no documented benefit; code queries have exact-match paths.
- **Trigram tokenizer.** Rejected: substring semantics change exact-token
  matching, the index bloats, and it solves neither morphology merging nor
  F5.
- **ICU / external tokenizer.** Rejected: dependency + Windows-CI portability
  risk for a marginal stem-quality gain over porter.
- **Query-time-only stemming** (stem the tokens, leave the index). Rejected:
  asymmetric — it would only match facts already containing the stemmed form;
  porter's index+query symmetry is the correct mechanism.
- **LLM-based subquestion splitting.** Rejected: the search core is
  deterministic and dependency-free on the query path.
- **Larger default k instead of coverage.** Rejected: raises token cost on
  every query and still promises no coverage (rank 6 becomes rank 11 on the
  next corpus growth).
- **P7.2 before P7.1.** Rejected: allocation measured on a matching layer
  that is about to change would have to be re-measured anyway.

### Non-goals (deferred)

- Stemming on the code/symbol side — re-evaluate only with documented
  code-side evidence.
- F5 coverage on the code side (the rubric has no compound-code case yet).
- Stemming beyond English porter (other languages, light suffix stripping).
- Splitting on semantic boundaries without explicit markers — the marker
  table stays conservative.
- Any MCP tool-surface change; the tool count stays 20.

### Implementation order

1. **P7.1:** `db.py` tokenizer + version bump → porter/migration unit tests
   (fail → pass) → full bench re-measurement (facts, code, nonsense, p95) →
   README/CHANGELOG.
2. **P7.2:** split heuristic + interleave in the fact path → unit tests
   (split cases, coverage guarantee, OOV guard, k-cap) → bench + usefulness
   Mode B re-run (T9 one-shot evidence).
3. **Records:** `memory/semantic-memory.md` facts (stemming shipped; F5
   disposition with re-run evidence), `bench/usefulness.md` findings register
   (F5 marked resolved — or its disposition updated with the measured
   effect), README (fact-side stemming note), CHANGELOG Unreleased, and the
   deferred-register line below removed as part of this plan's own edit (it
   moves from "deferred" to "planned", as P6 did).

### Gates and verification

- `.venv/bin/python -m pytest` full suite; `ruff check .`.
- Bench gates re-measured **separately after P7.1 and after P7.2**, each
  delta documented against the P4-final/P5 baseline (decisions recall/
  precision 1.0, facts 0.875, code recall/precision 1.0, MRR 0.972, nonsense
  0 facts, warm recall p95 ≈ 8 ms): facts ≥ 0.9375 expected after P7.1
  (Q-B recovery), nonsense 0 throughout, code numbers identical.
- No-embeddings fallback sim (the `PYTHONPATH=/tmp/...` probe) stays green —
  the fact path must work text-only (stemming is FTS-side; the interleave
  must not require vectors).
- Mode B usefulness re-run 11/11 with T9's evidence on the first facts call.

---

## Deferred register (carried over)

Live proposals, deferred by decision — not outstanding work:

- Invariant tagging ("must never" vs soft preferences) — bullet-convention
  change; its own phase. Design intentionally on hold until a compliance or
  drift run shows it needs a class distinction.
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