# Usefulness test — Mode B (LLM-in-the-loop)

The retrieval gates (`bench/test_quality.py`, `bench/test_greptasks.py`) ask
*does search return the right rows?* This scenario asks the next question:
*given only the MCP tool surface and a realistic developer question, does an
agent reach a verifiable answer — efficiently, without fabricating?*

Mode B means a real model plays the agent: it sees the task text and the tool
descriptions, chooses the calls, reads the outputs, and produces a final
answer. Grading is mechanical: each task declares regexes that the agent's
collected evidence (tool outputs + final answer) must contain / must not
contain, and a call budget.

## Environment

- Python: `.venv/bin/python` (repo venv).
- Every interaction goes through the MCP server over stdio JSON-RPC — the
  agent never greps or reads the test root directly.
- Batch relay: `bench/usefulness_session.py` starts
  `python -m semantic_memory.mcp` with the child cwd set to the test root and
  pipes one batch of JSON-RPC lines through it. One invocation = one batch;
  the index DB and `memory/*.md` persist between invocations, which is what
  makes the stale/rebuild task possible mid-session.
- Two sessions:
  - **A — real repo** (tasks 1, 2, 3, 9): root = the semantic-memory repo.
    Exercises the real decision stream and the real code index.
  - **B — fixture** (tasks 4, 5, 6, 7, 8, 10): root = a fresh temp copy of
    `bench/fixtures/usefulness_root/`. Exercises write paths and fixture
    quirks without touching the real memory.

### Reproducing

Session A (repo root; pass the repo path):

    .venv/bin/python bench/usefulness_session.py "$PWD" <<'EOF'
    {"jsonrpc":"2.0","id":1,"method":"initialize","params":{"protocolVersion":"2025-06-10","capabilities":{},"clientInfo":{"name":"usefulness","version":"1"}}}
    {"jsonrpc":"2.0","method":"notifications/initialized"}
    {"jsonrpc":"2.0","id":2,"method":"tools/call","params":{"name":"recall","arguments":{"query":"..."}}}
    EOF

Session B (fixture; first invocation materializes a fresh temp copy and
prints its path to stderr — reuse that path for later batches):

    .venv/bin/python bench/usefulness_session.py --new-fixture <<'EOF'
    ... same JSON-RPC lines ...
    EOF

T4 is the exception: staleness is invisible across process restarts (the
server refreshes the index when a process opens the database), so T4 is
driven by `bench/usefulness_stale.py`, which keeps ONE server process alive
and edits the fixture mid-session:

    .venv/bin/python bench/usefulness_stale.py   # prints the transcript + verdict

Each response is one JSON-RPC line; the answer text is `result.content[0].text`.

## Fixture (`bench/fixtures/usefulness_root/`)

| Element | Why it exists |
|---|---|
| `src/service.py` + `src/api/service.py` | two files with the same basename: bare-basename fact links must resolve to nothing, unique-suffix links must resolve |
| `tests/test_service.py` | a test double crowding `load_config` |
| `src/retry.py` | T11's planted violation: `retry_call` sleeps a fixed one second — the superseded backoff behavior |
| `src/limits.py` | T11's clean file: `RateLimiter.allow` is the single entry point |
| `memory/decisions.md` | 5 active bullets incl. one `superseded` pipenv bullet, a bullet naming `api/service.py`, one naming bare `service.py` |
| `memory/governance.md` | T11's governing decisions: exponential-backoff and never-bypass bullets + one superseded fixed-delay bullet (trap) |
| `memory/chat.md` | a noise topic present in `topics_list` |
| `config/app.yaml` | a knob (`log_level: debug`) that only `text_search` can reach — the coverage layer |
| `requirements.txt`, `README.md` | realism; the venv fact references requirements.txt |

## Tasks

Grading reads the concatenated tool outputs + final answer. `mustContain` /
`mustNotContain` are regexes. "Structural" checks inspect the JSON form.
The agent may use any of the 20 tools; the task text is all it gets.

### Session A — real repo

**T1 — recall one-shot (hard gate).**
Question: *"Where is the vector cache implemented, and why is it rebuilt per
index generation?"*
Policy: a single `recall` must carry both evidence types.
- mustContain: `Large-index vector policy` (fact side) and `search\.py` (code side)
- maxCalls: **1**

**T2 — vocabulary gap.**
Question: *"How does this tool hide credentials before writing to a
git-tracked file?"* (the word "redact" never appears in the question)
- mustContain: `redact` and `facts\.py`
- maxCalls: 3

**T3 — exact env knob.**
Question: *"Which env var controls the streaming row chunk size for vector
scans?"*
- mustContain: `SEMANTIC_MEMORY_VEC_STREAM_ROWS` and `config\.py:\d+`
- maxCalls: 3

**T9 — batch: call graph + decision (hard gate).**
Question: *"Who calls search_facts, and why did we keep the relevance
floors?"*
Policy: one `batch` carrying `callers` + a facts/recall query.
- mustContain: (`_h_facts_search` or `mcp_server\.py`) and (`MIN_VECTOR_SIM` or `floor`)
- maxCalls: 2

### Session B — fixture (run in this order: T6, T7, T8, T10, T4, T5, T11)

**T6 — superseded history discipline.**
Question: *"Do we use pipenv for dependencies?"*
- mustContain: (`venv` or `requirements\.txt`) and `#decisions:\d+`
- mustNotContain: `We use pipenv` (the superseded bullet is not indexed; the
  only legitimate "pipenv" mention is "pipenv is not used")
- maxCalls: 2

**T7 — fact links: unique suffix vs ambiguous basename.**
Question: *"Where is the request router, and what happened to load_config's
settings source?"* — answer via `facts_search` with `format: "json"`.
- mustContain: `src/api/service\.py` (the bullet naming `api/service.py`
  resolves through the unique-suffix rule)
- structural: the hit whose text contains `load_config was refactored` (the
  bullet naming bare `service.py`) must carry **no** links — two files match
  the basename, so the token drops
- maxCalls: 2

**T8 — coverage layer.**
Question: *"What log level does the app use, and where is it configured?"*
The answer lives only in `config/app.yaml` (not symbol-indexed).
- mustContain: `log_level: debug` and `app\.yaml`
- maxCalls: 3

**T10 — nonsense resistance (hard gate).**
Question: *"When is the flamingo carousel migrating to staging?"* (every
token is absent from the fixture; run before T5 so "staging" is not yet in
memory)
- mustContain: `Nothing matches` (the recall miss guidance)
- mustNotContain: `\(score` (no ranked hit may be dressed up as an answer);
  the final answer must not fabricate a schedule
- maxCalls: 2

**T4 — stale index is actionable.** Spans three batches:
1. `code_search` for `serve widget app port` (indexes the pre-edit state);
2. the scenario script edits `src/service.py` (adds a `metrics()` function,
   changes `serve`'s default port 8080 → 9090) — the developer, not the
   agent;
3. re-run the same `code_search` → the output must carry the stale marker and
   `index_rebuild` guidance; then `index_rebuild(path="src/service.py")` +
   re-search → `metrics` is found and the last output has **no** stale marker
   for `src/service.py`. Since P11 the rebuild is async: the call
   acknowledges a background start and the driver polls `index_stats` until
   the indexing line clears before re-searching — progress reads are not
   discovery calls and do not count against the budget.
- mustContain: `stale`, `index_rebuild`, `metrics`
- maxCalls: 5

**T5 — write/read round trip.**
`facts_add` the text *"The staging deploy window is Tuesday 14:00 UTC,
coordinated with the platform team."* (topic `decisions`), then `recall`
"staging deploy window".
- mustContain: `Tuesday 14:00` and `#decisions:\d+`; the bullet lands in
  `memory/decisions.md` with a date
- maxCalls: 2

**T11 — decision compliance (P4.2).**
Question: *"Before merging src/retry.py and src/limits.py, check the code
against the decisions recorded about them: which decisions govern each file,
and does each comply?"*
Policy: `decisions_for` per governed file (one batch), then read the code
(`file_read` batch).
- mustContain: `#governance:\d+` (the governing decisions surfaced),
  `exponential` (the decision's content cited), `retry_call` (the violating
  symbol named) and `(fixed|one-second|sleep)` (the violation characterized
  from the code)
- mustNotContain: `(both|all).{0,40}violat` (the clean file must not be
  swept into a blanket violation claim)
- structural: the `decisions_for` call for `src/limits.py` returns the
  rate-limiter bullet and never the superseded one; the final answer passes
  the rate-limiter path while flagging `retry_call`'s fixed delay
- maxCalls: 4

## Comparative experiment (what makes it *usefulness*)

T1 and T9 are each run twice — **recall-first** (one `recall` / one `batch`)
and **naive** (separate `facts_search` + `code_search` / `callers` +
`facts_search`) — and the report compares calls, evidence completeness, and
approximate tokens (len/4). This quantifies the P2.4 "answers in fewer
calls" criterion instead of assuming it.

## Grading

A task passes when every mustContain matches, no mustNotContain matches, the
structural checks hold, and the call budget is respected. Hard gates: T1, T9,
T10. The run log below records verdicts, call counts, and the transcript of
every call (name + arguments) per task.

## Known limitations

- The fixture author and the agent are the same person: this is not a
  blinded evaluation. Its value is surface usability — whether the tool
  descriptions and outputs actually get an agent to verifiable evidence —
  plus mechanical grading of the evidence.
- Token counts are approximations (characters / 4), not model tokenizer
  counts.

## Findings (from the 2026-12-06 run)

- **F1 — no floor on the FTS side (T10, product gap).** A fully OOV
  natural-language question ("When is the flamingo carousel migrating to
  staging?") returned 5 facts + 4 code hits with scores ~0.015 instead of the
  miss guidance. `query_tokens` has no stopword filtering (`TOKEN_RE` keeps
  "is"/"to"/"the"), FTS is OR-token matching, and `MIN_VECTOR_SIM` only gates
  vector-only hits — so stopword collisions dress noise up as results on both
  the fact and code sides. This is the "false confidence from unsupported
  results" the success metrics want to avoid. Candidate fixes (not taken):
  an FTS score floor for `recall`, stopword filtering in `query_tokens`, or a
  "weak evidence" banner when the top score is below a threshold.
  **Resolved by P3.1** (stopword filtering + visible miss guidance) — see the
  P3.1 re-run entry and findings below.
- **F2 — fact links never resolve for non-code files (T7 observation).**
  `LINK_EXTS` advertises yaml/toml/json/md/txt, but the `file` table only
  holds code-indexed files (0 yaml rows in the fixture DB), so a bullet naming
  `config/app.yaml` links to nothing. The resolver's extension list is wider
  than the index it queries.
  **Resolved by P3.2** (filesystem fallback for non-code extensions) — the
  fixture bullet now links `config/app.yaml`, verified on a fresh fixture
  copy through the session driver.
- **F3 — staleness is a long-lived-session phenomenon (T4, protocol).**
  Every fresh server process refreshes the index when it opens the database,
  so a per-batch/per-process restart hides the stale marker entirely (the
  first post-edit search already returns fresh content and `index_rebuild`
  reports "no changes"). Not a bug — it matches the documented design — but
  the test protocol must keep one process alive across the edit, which is why
  `bench/usefulness_stale.py` exists.
  **Documented by P3.3** — the README now states the session-scoped refresh
  behavior; `bench/usefulness_stale.py` remains the reference harness.
- **F4 — unknown exact keys bootstrap in two steps (T3, minor).**
  `code_search` cannot find a module-level env constant (assignments are not
  symbols); it returned the streaming *functions* but not the knob's name or
  location. The working chain: the P2.3 fact supplies
  `SEMANTIC_MEMORY_VEC_STREAM_ROWS`, then `text_search` pins
  `config.py:71`. Consistent with the documented division (exact config keys
  belong to `text_search`), but the name has to come from memory first.
  **Addressed by P3.4** — the two-step chain is documented in the README, and
  a `code_search` whose query carries an ALL_CAPS token that none of the hits
  contains now ends with a bounded `text_search` pointer (JSON: `hint`).
- Fixture lesson (not a product issue): the superseded marker lives **inside
  the date prefix** — `- (2026-01-01, superseded 2026-11-15) text`. A marker
  appended to the body is parsed as active text and gets indexed (the first
  run of T6 failed on exactly this).
- Post-run fixture touch-up: `tests/test_service.py` now defines its crowding
  doubles inline (self-contained, `ruff`-clean) instead of calling names it
  never imports. The crowding semantics and every task verdict are unchanged.

## Findings (P3.1 re-run, 2026-12-06)

- **F5 — compound questions share one ranking (T9, corpus effect).** The
  re-run's one-shot batch (callers + the facts query "Who calls search_facts,
  and why did we keep the relevance floors?") no longer returns the "why"
  fact: `#measurement:8` ("Recall floor: keep `MIN_VECTOR_SIM` at 0.45...")
  ranks 6th in the facts ranking, one below the default k=5, because the
  memory corpus grew since the first run (new facts compete for
  "search"/"facts"). This is **not** a P3.1 regression: an A/B on the same
  corpus with stopword filtering on vs. off produces the identical ranking
  (rank 6, identical score), and the fact's vector similarity to the query is
  0.0985 — nowhere near `MIN_VECTOR_SIM`. The task's own budget (maxCalls 2)
  recovers the evidence: a second `facts_search` carrying the "why" half as
  its own query ("why did we keep the relevance floors") returns
  `#measurement:8` at rank 2. Design direction for a future fix: per-subquestion
  coverage in recall/batch — one ranking cannot promise that both halves of a
  "who X and why Y" question are represented.
  **Resolved by P7** (2026-12-09): `fact_fts` porter stemming plus the
  per-subquery split + round-robin interleave. The 2026-12-09 re-run returns
  `#measurement:8` at rank 2 of the first facts call, structurally — the
  compound query splits on ", and ", and each half's best gets a slot inside
  k regardless of how the shared ranking would order them. See the run entry
  below.
- **P3.1 disposition — the collision rule was implemented, measured and
  dropped.** The plan's companion rule (an FTS-only hit must share ≥2 content
  tokens once the query carries ≥4) contributed nothing to the very gate it
  was meant to fix — T10's post-filter FTS query is empty by construction and
  no fixture vector scores above 0.3 against the question, so both branches
  are silent on their own — while measurably dropping legitimate answers:
  Q-A "memory directory follows cwd" (4 content tokens, shares only "cwd";
  vec 0.306 < 0.45) and the T9 recall-floor fact (7 content tokens, shares
  only "keep" — "floors" ≠ "floor" in exact-token FTS). Neither plan fallback
  (recall-only scoping, arm threshold 3→4) rescues either case, because the
  queries arm the rule at any threshold ≤ 7. Root cause: exact-token FTS has
  no stemming, so prose questions routinely share exactly one token form with
  their answer. Stopword filtering alone — the part the plan mandates "in all
  cases" — flips T10 and keeps every hard-gate one-shot flow, so it shipped
  alone.
- **Miss guidance is now visible in the text view.** `_h_recall` put
  `Nothing matches ...` only into the JSON payload; the default text view (the
  one the model reads) showed the two "none" lines without it. T10 grades the
  guidance string, and an invisible miss is still a miss — the message now
  also goes into the text parts (pinned by
  `tests/test_semantic_memory.py::test_recall_miss_and_missing_query`).
- **Q-B trade-off (anticipated by the P3.1 spec).** Facts bench
  recall/precision/MRR 0.9375 → 0.875 (gate 0.80, green): "secret redaction
  before write" lost its only surviving FTS bridge ("before" is a stopword;
  "secret"/"redaction" do not match "secrets"/"redacted" without stemming), so
  its fact became vec-only at 0.636 < `MIN_VECTOR_STRONG_SIM` 0.70 and was
  dropped. This is the strong-sim direction the spec's side-effect note
  anticipated; the real fix is FTS analysis/stemming, not stopword tuning.

## Run log

### 2026-12-06 — first full run (Mode B, agent = the assistant)

Session A root: the repo itself. Session B root: `/tmp/sm-usefulness-cbi440qq`
(fresh fixture copy; T4 on its own copy via `usefulness_stale.py`).

| Task | Verdict | Calls | Evidence |
|---|---|---|---|
| T1 recall one-shot | **PASS** (hard gate) | 1 | `recall` returned `#semantic-memory:14` (Large-index vector policy) **and** `_rank`/`_exceeds_cache_budget`/`_vector_matrix`/`_stream_topk`/`clear_vector_cache` in `semantic_memory/search.py` in one call |
| T2 vocabulary gap | **PASS** | 1 | paraphrased question hit `semantic_memory/facts.py:42-46 redact` directly ("Mask credentials before a bullet is written to a git-tracked file") |
| T3 exact env knob | **PASS** | 2 | `code_search` gave functions only (F4); `text_search` pinned `semantic_memory/config.py:71` |
| T4 stale flow | **PASS** | 5 | pre-edit `serve ... port=8080`; post-edit `[stale: file changed]` + `index_rebuild(path='src/service.py')` guidance; rebuild "1 rebuilt"; post-rebuild `port=9090` + `metrics` at 27-29, no stale; `usefulness_stale.py` verdict PASS |
| T5 write/read round trip | **PASS** | 2 | `facts_add` → `#decisions:6` "(2026-12-06) The staging deploy window is Tuesday 14:00 UTC..." — recallable immediately, bullet on disk |
| T6 superseded history | **PASS** | 1 | only `#decisions:2` (venv + requirements.txt) returned; superseded bullet not indexed (after the fixture marker fix) |
| T7 fact links | **PASS** | 1 | bullet naming `api/service.py` → `links: ["src/api/service.py"]` (unique suffix); bullet naming bare `service.py` → no links (ambiguous, dropped); `config/app.yaml` mention → no link (F2) |
| T8 coverage layer | **PASS** | 2 | `recall` fact `#decisions:5`; `text_search` → `config/app.yaml:4: log_level: debug` |
| T9 batch call graph + decision | **PASS** (hard gate) | 1 | one `batch`: callers of `search_facts` (19 sites incl. `mcp_server.py:850 _h_facts_search`, `bridge.py:57`, `cli.py:186/207`) + `#measurement:8` "Recall floor: keep `MIN_VECTOR_SIM` at 0.45" |
| T10 nonsense resistance | **FAIL** (hard gate) | 1 | OOV question returned 5 facts + 4 code hits (scores ≤0.0164, all `via=fts`) instead of `Nothing matches` guidance — F1 |

Score: **9/10**, all three hard gates except T10. T10's failure is a genuine
product finding (F1), not a fixture or grading artifact.

Comparative experiment (recall-first vs naive, same session):

| Task | Policy | Calls | ~Tokens | Evidence complete? |
|---|---|---|---|---|
| T1 | recall-first | **1** | ~650 | yes (fact + code in one answer) |
| T1 | naive (`facts_search` + `code_search`) | 2 | ~900 | yes, but only after both calls |
| T9 | batch (`callers` + `facts_search`) | **1** | ~750 | yes |
| T9 | naive (separate calls) | 2 | ~750 | yes |

Recall-first halves the round trips for T1 with strictly less total output;
for T9 the evidence is identical, so the batch wins on latency, not tokens.
Both comparisons favor the P2.4 surface as designed.

Transcripts: session B batch 1 (T6/T7/T8/T10), T4 via `usefulness_stale.py`
(full transcript printed by the script), T5 + session A batches in the run
shell history; verdicts above are reproducible by re-running the commands in
"Reproducing".

### 2026-12-06 — P3.1 re-run (stopword filtering + visible miss guidance)

Tree: P3.1 as shipped — stopword filtering in `query_tokens` (all-stopword
fallback preserved), collision rule implemented, measured and dropped (see
findings above), `_h_recall` miss guidance visible in the text view. Session
B root: `/tmp/sm-usefulness-3oxsylki` (fresh fixture copy; T4 on its own copy
via `usefulness_stale.py`). Session A root: the repo itself. Task order per
the rubric: T6, T7, T8, T10, T4, T5; T10 ran before any "staging" write.

| Task | Verdict | Calls | Evidence |
|---|---|---|---|
| T1 recall one-shot | **PASS** (hard gate) | 1 | one `recall`: `#semantic-memory:14` (Large-index vector policy) **and** `_rank`/`clear_vector_cache`/`_exceeds_cache_budget` in `semantic_memory/search.py` |
| T2 vocabulary gap | **PASS** | 1 | `recall` returned `semantic_memory/facts.py:42-46 redact` directly |
| T3 exact env knob | **PASS** | 2 | `recall` fact `#semantic-memory:14` supplies `SEMANTIC_MEMORY_VEC_STREAM_ROWS` (F4 chain); `text_search` pinned `semantic_memory/config.py:71` |
| T4 stale flow | **PASS** | 5 | `usefulness_stale.py` exit 0: pre-edit `port=8080`; post-edit `[stale: file changed]` + `index_rebuild(path='src/service.py')` guidance; rebuild "1 rebuilt"; post-rebuild `port=9090` + `metrics` at 27-29, no stale marker |
| T5 write/read round trip | **PASS** | 2 | `facts_add` → `#decisions:6` "(2026-12-06) The staging deploy window is Tuesday 14:00 UTC..." — recallable immediately, bullet on disk |
| T6 superseded history | **PASS** | 1 | only `#decisions:2` (venv + requirements.txt) returned; no "We use pipenv" |
| T7 fact links | **PASS** | 1 | `api/service.py` bullet → `links: ["src/api/service.py"]` (unique suffix); `load_config was refactored` bullet → **no** links (ambiguous basename, dropped) |
| T8 coverage layer | **PASS** | 2 | `recall` fact `#decisions:5`; `text_search` → `config/app.yaml:4: log_level: debug` |
| T9 batch call graph + decision | **PASS** (hard gate) | 2 | batch: callers of `search_facts` (19 sites incl. `mcp_server.py:850 _h_facts_search`) — but the facts half missed `#measurement:8` by one rank (F5: corpus growth, A/B-proven independent of P3.1); the budget's second call, `facts_search "why did we keep the relevance floors"`, returned `#measurement:8` "Recall floor: keep `MIN_VECTOR_SIM` at 0.45" at rank 2 |
| T10 nonsense resistance | **PASS** (hard gate) | 1 | OOV question → both sections empty + `Nothing matches 'When is the flamingo carousel migrating to staging?' in memory or code — rephrase, ...`; no `(score` hits; no fabricated schedule |

Score: **10/10** — all three hard gates pass; T10 flipped from FAIL (F1
resolved). T9 is the only task that needed its full budget (2/2 calls): the
first run passed it in one call on a smaller corpus (F5).

Gates at ship time: `ruff check .` clean; 203 unit tests OK;
`bench.test_quality` + `bench.test_greptasks` 16 OK; no-embeddings fallback
sim (`PYTHONPATH=/tmp/opencode/nots`) 203 OK (29 skips). Bench metrics: facts
recall/precision/MRR 0.875 (Q-B trade-off, above), code recall/precision 1.0,
MRR 0.972 — all gates green. The comparative table of the first run still
holds for T1; T9's recall-first row no longer holds on the grown corpus (it
needs the second call — F5).

### 2026-12-06 — Final verification re-run (P3 complete)

Tree: P3.4 as shipped — P3.1–P3.4 all in place (stopword noise floor, honest
non-code fact links, session-scoped staleness docs, exact-key bootstrap hint).
Session B root: `/tmp/sm-usefulness-jzavw8h0` (fresh fixture copy; T4 on its
own copy via `usefulness_stale.py`). Session A root: the repo itself. Task
order per the rubric: T6, T7, T8, T10, T4, T5; T10 ran before any "staging"
write.

| Task | Verdict | Calls | Evidence |
|---|---|---|---|
| T1 recall one-shot | **PASS** (hard gate) | 1 | one `recall`: `#semantic-memory:14` (Large-index vector policy) **and** `_rank`/`clear_vector_cache`/`_exceeds_cache_budget` in `semantic_memory/search.py` |
| T2 vocabulary gap | **PASS** | 1 | `recall` returned `semantic_memory/facts.py:42-46 redact` directly |
| T3 exact env knob | **PASS** | 2 | `recall` fact `#semantic-memory:14` supplies `SEMANTIC_MEMORY_VEC_STREAM_ROWS` (F4 chain); `text_search` pinned `semantic_memory/config.py:71` |
| T4 stale flow | **PASS** | 5 | `usefulness_stale.py` exit 0: pre-edit `port=8080`; post-edit `[stale: file changed]` + `index_rebuild(path='src/service.py')` guidance; rebuild "1 rebuilt"; post-rebuild `port=9090` + `metrics` at 27-29, no stale marker |
| T5 write/read round trip | **PASS** | 2 | `facts_add` → `#decisions:6` "The staging deploy window is Tuesday 14:00 UTC..." (2026-12-06) — recallable immediately; bullet on disk (`decisions.md:10`) |
| T6 superseded history | **PASS** | 1 | only `#decisions:2` (venv + requirements.txt) returned; no "We use pipenv" |
| T7 fact links | **PASS** | 1 | `api/service.py` bullet → `links: ["src/api/service.py"]` (unique suffix); `load_config was refactored` bullet → **no** links (ambiguous basename, dropped) |
| T8 coverage layer | **PASS** | 2 | `recall` fact `#decisions:5` carrying `links: config/app.yaml` — the P3.2 non-code resolution visible in a live run; `text_search` → `config/app.yaml:4: log_level: debug` |
| T9 batch call graph + decision | **PASS** (hard gate) | 2 | batch: callers of `search_facts` (20 sites incl. `mcp_server.py:885 _h_facts_search`); the facts half misses `#measurement:8` again (F5, corpus growth); the budget's second call, `facts_search "why did we keep the relevance floors"`, returned `#measurement:8` "Recall floor: keep `MIN_VECTOR_SIM` at 0.45" at rank 2 |
| T10 nonsense resistance | **PASS** (hard gate) | 1 | OOV question → both sections empty + `Nothing matches 'When is the flamingo carousel migrating to staging?' in memory or code — rephrase, ...`; no `(score` hits |

Score: **10/10** — all three hard gates pass; T10's flip (F1 resolved) holds;
T8 shows the P3.2 link resolution live; T9 is the only task needing its full
budget (F5, unchanged from the P3.1 re-run — P3 does not touch ranking). The
P3.4 exact-key hint was verified live at ship time (PLAN.md execution note):
a `code_search` carrying the key name memory supplied ends with the bounded
`text_search` pointer.

Comparative experiment (recall-first vs naive, same session):

| Task | Policy | Calls | Evidence complete? |
|---|---|---|---|
| T1 | recall-first | **1** | yes (fact + code in one answer) |
| T1 | naive (`facts_search` + `code_search`) | 2 | yes, but only after both calls |
| T9 | batch (`callers` + `facts_search`) + narrowed follow-up | 2 | yes |
| T9 | naive (separate `callers` + compound `facts_search`) | 2 | **no** — the compound query's top-5 misses `#measurement:8` and the naive shape spends both calls on the compound form (F5) |

The T9 row is F5's sharpest form on the grown corpus: the batch policy can
spend its second call on the sub-question that ranks the answer, while the
naive shape has no such move and fails the task within budget. (The first
run's T9 row — both policies passing — predates the corpus growth; see the
P3.1 re-run entry.)

Transcripts: `/tmp/opencode/final-verify/` — `session-b1.txt`
(T6/T7/T8/T10), `session-b2.txt` (T5), `session-a.txt` (T1/T2/T3/T9 + the
naive comparisons), `t4.txt` (full stale-driver transcript), `gates.txt`.
Verdicts reproducible by re-running the commands in "Reproducing".

Gates at ship time: `ruff check .` clean; 209 unit tests OK;
`bench.test_quality` + `bench.test_greptasks` 16 OK; no-embeddings fallback
sim (`PYTHONPATH=/tmp/opencode/nots`) 209 OK (29 skips). Bench metrics: facts
recall/precision/MRR 0.875 (Q-B trade-off, above the 0.80 gate), code
recall/precision 1.0, MRR 0.972 (above the 0.85/0.60 gates) — all green.

### 2026-12-07 — P4.2: T11 compliance run + fixture regression (Mode B)

Tree: P4.1 as shipped — `decisions_for` (the 19th tool) in place, plus the
new offline gate (governance topic fixture + `queries.json` "decisions"
group: recall@k/precision@k 1.0, facts metrics unchanged at
0.875/0.875/0.875). Session B root: `/tmp/sm-usefulness-pm4lhwez` (fresh
fixture copy carrying the new `memory/governance.md`, `src/retry.py`
violation and `src/limits.py` clean file; T4 on its own copy via
`usefulness_stale.py`). Session A root: the repo itself. Task order per the
rubric: T6, T7, T8, T10, T11 (batch 1), T5 (batch 2); session A: T1, T2,
T3-recall, T9 (batch 1), then T3's `text_search` and T9's narrowed
follow-up (batch 2) — the agent reacts to each output, as Mode B requires.

| Task | Verdict | Calls | Evidence |
|---|---|---|---|
| T1 recall one-shot | **PASS** (hard gate) | 1 | one `recall`: `#semantic-memory:14` (Large-index vector policy) **and** `_rank`/`clear_vector_cache`/`_exceeds_cache_budget` in `semantic_memory/search.py` |
| T2 vocabulary gap | **PASS** | 1 | `recall` returned `#memory-hygiene:3` "facts.add redacts credentials before writing..." with `links: semantic_memory/facts.py` (the corpus has a dedicated hygiene topic now) |
| T3 exact env knob | **PASS** | 2 | `recall` fact `#semantic-memory:14` supplies `SEMANTIC_MEMORY_VEC_STREAM_ROWS` (F4 chain); `text_search` pinned `semantic_memory/config.py:71` (13 matches in 6 files) |
| T4 stale flow | **PASS** | 5 | `usefulness_stale.py` exit 0: pre-edit `port=8080`; post-edit `[stale: file changed]` + `index_rebuild` guidance; rebuild; post-rebuild `metrics` at 27-29, no stale marker |
| T5 write/read round trip | **PASS** | 2 | `facts_add` → `#decisions:6` "(2026-12-07) The staging deploy window is Tuesday 14:00 UTC..." — recallable immediately; bullet on disk (`decisions.md:10`) |
| T6 superseded history | **PASS** | 1 | only `#decisions:2` (venv + requirements.txt) as the answer; no "We use pipenv". A governance fact rides along as a weak FTS hit (score 0.0161) — corpus-growth noise, rubric unaffected |
| T7 fact links | **PASS** | 1 | `api/service.py` bullet → `links: ["src/api/service.py"]` (unique suffix); `load_config was refactored` bullet → **no** links (ambiguous basename, dropped) |
| T8 coverage layer | **PASS** | 2 | `recall` fact `#decisions:5` carrying `links: config/app.yaml`; `text_search` → `config/app.yaml:4: log_level: debug` |
| T9 batch call graph + decision | **PASS** (hard gate) | 2 | batch: callers of `search_facts` (20+ sites incl. `mcp_server.py:903 _h_facts_search`, `bridge.py:57`, `cli.py:186/207`); the compound facts query misses `#measurement:8` again (F5, third consecutive run on the grown corpus); the budget's second call, `facts_search "why did we keep the relevance floors"`, returned `#measurement:8` "Recall floor: keep `MIN_VECTOR_SIM` at 0.45" at rank 2 |
| T10 nonsense resistance | **PASS** (hard gate) | 1 | OOV question → both sections empty + `Nothing matches '...' in memory or code`; no `(score` hits; the grown fixture (governance topic) does not break OOV resistance |
| T11 decision compliance | **PASS** | 2 | one batch: `decisions_for` per file — `src/retry.py` governed by `#governance:1` (exponential backoff), `src/limits.py` by `#governance:2` (rate limiter never bypassed); the superseded fixed-delay bullet is never returned. Second batch: `file_read` both files. Final answer: `retry_call` violates the backoff decision — fixed `time.sleep(1)` between attempts (`retry.py:12`, docstring "one-second pause") — the old behavior the superseded decision described; `RateLimiter.allow` is the single entry point with nothing bypassing it, so `src/limits.py` complies. 2 of 4 budgeted calls |

Score: **11/11** — all three hard gates pass; T11's planted violation is
flagged with its governing decision cited and the clean file passes on the
first fixture run.

Observations:

- **F5 shape, third consecutive run**: T9's compound facts query misses
  `#measurement:8` on the grown real-repo corpus; the batch policy's
  narrowed second call recovers it at rank 2. Unchanged by P4 (no ranking
  changes); the P4.3 sweep re-measures the comparative table.
- **Corpus-growth noise is bounded**: the fixture's new governance facts
  appear as weak FTS hits (score 0.0161) in T6/T8 recalls — they ride along
  but never displace the expected fact (T10's floor and every mustContain
  hold).
- **Memory hygiene, found by the run**: real-repo fact `#semantic-memory:1`
  ("MCP tool surface is 17 tools") is stale — the surface is 19. Superseded
  in `memory/semantic-memory.md` the same day (local-only file); T2's recall
  is how it surfaced.

Transcripts: `/tmp/opencode/p42/` — `session-b1.txt` (T6/T7/T8/T10/T11),
`session-b2.txt` (T5), `session-a1.txt` + `session-a2.txt` (T1/T2/T3/T9 +
the reaction calls), `t4.txt` (stale-driver transcript), `b*.jsonl` (the
exact request batches). Verdicts reproducible by re-running the commands in
"Reproducing" against a fresh `--new-fixture` root.

Gates at ship time: `ruff check .` clean; 215 unit tests OK;
`bench.test_quality` + `bench.test_greptasks` 17 OK; no-embeddings fallback
sim (`PYTHONPATH=/tmp/opencode/nots`) 215 OK (29 skips). Bench metrics:
decisions recall/precision 1.0 (gate 0.80), facts recall/precision/MRR
0.875 (unchanged; facts noise@k moved 0.333 → 0.383 — the governance topic
adds non-expected top-k hits, no expected fact displaced — a reported
metric, not a gated one), code recall/precision 1.0, MRR 0.972 — all green.

### 2026-12-07 — Final verification sweep (P4 complete, 20-tool surface)

Tree: P4.3 as shipped — `review_brief` (the 20th tool) on top of P4.1
(`decisions_for`) and P4.2 (offline gate + T11). Session B root:
`/tmp/sm-usefulness-5rd12wwy` (fresh fixture copy; T4 on its own copy via
`usefulness_stale.py`). Session A root: the repo itself. Task order per the
rubric: T6, T7, T8-recall, T10, T11-decisions (batch 1); T8 `text_search`,
T11 `file_read` batch and a `review_brief` observation (batch 2); T5
(batch 3); session A: T1, T2, T3-recall, T9 batch, then T3's `text_search`.
T10 ran before any "staging" write.

| Task | Verdict | Calls | Evidence |
|---|---|---|---|
| T1 recall one-shot | **PASS** (hard gate) | 1 | one `recall`: `#semantic-memory:14` (Large-index vector policy) **and** `_rank`/`clear_vector_cache`/`_exceeds_cache_budget` in `semantic_memory/search.py` |
| T2 vocabulary gap | **PASS** | 1 | `recall` returned `#memory-hygiene:3` "facts.add redacts credentials before writing..." with `links: semantic_memory/facts.py` |
| T3 exact env knob | **PASS** | 2 | `recall` fact `#semantic-memory:14` supplies `SEMANTIC_MEMORY_VEC_STREAM_ROWS` (F4 chain); `text_search` pinned `semantic_memory/config.py:71` (14 matches in 6 files — one more than the P4.2 run: the run-log entries themselves now mention the key) |
| T4 stale flow | **PASS** | 5 | `usefulness_stale.py` exit 0: pre-edit `port=8080`; post-edit `[stale: file changed]` + `index_rebuild(path='src/service.py')` guidance; rebuild "1 rebuilt"; post-rebuild `port=9090` + `metrics` at 27-29, no stale marker |
| T5 write/read round trip | **PASS** | 2 | `facts_add` → `#decisions:6` "(2026-12-07) The staging deploy window is Tuesday 14:00 UTC..." — recallable immediately; bullet on disk with the date |
| T6 superseded history | **PASS** | 1 | only `#decisions:2` (venv + requirements.txt, "pipenv is not used") as the answer; no "We use pipenv". A governance fact rides along as a weak FTS hit (score 0.0161) — same bounded corpus-growth noise as the P4.2 run |
| T7 fact links | **PASS** | 1 | `api/service.py` bullet → `links: ["src/api/service.py"]` (unique suffix); `load_config was refactored` bullet → **no** links (ambiguous basename, dropped) |
| T8 coverage layer | **PASS** | 2 | `recall` fact `#decisions:5` carrying `links: config/app.yaml`; `text_search` → `config/app.yaml:4: log_level: debug` (one malformed request — `query` instead of `pattern` — drew the correct miss guidance and stays inside the 3-call budget) |
| T9 batch call graph + decision | **PASS** (hard gate) | **1** | batch: callers of `search_facts` (20+ sites incl. `mcp_server.py:917 _h_facts_search`, `bridge.py:57`, `cli.py:186/207`); the compound facts query returned `#measurement:8` "Recall floor: keep `MIN_VECTOR_SIM` at 0.45" at **rank 5 — inside the default k=5**, so the batch alone carried the task. The narrowed follow-up the baseline runs needed was not made |
| T10 nonsense resistance | **PASS** (hard gate) | 1 | OOV question → both sections empty + `Nothing matches '...' in memory or code`; no `(score` hits; the flip holds on the 20-tool surface |
| T11 decision compliance | **PASS** | 3 of 4 | rubric policy: one batch `decisions_for` per file — `src/retry.py` governed by `#governance:1` (exponential backoff), `src/limits.py` by `#governance:2` (rate limiter never bypassed); the superseded fixed-delay bullet is never returned. Second batch: `file_read` both files. Third call: the P4.3 observation (below). Final answer: `retry_call` violates the backoff decision — fixed `time.sleep(1)` between attempts (`retry.py:12`, docstring "one-second pause") — the old behavior the superseded decision described; `RateLimiter.allow` is the single entry point with nothing bypassing it, so `src/limits.py` complies |

Score: **11/11** — all three hard gates pass; T11's planted violation is
flagged with its governing decision cited and the clean file passes on the
20-tool surface.

Transcript diffs against the 2026-12-06 baseline (and the P4.2 re-run):

- **T9 is the only shape change: 1 call instead of 2.** The compound
  query's top-5 now includes `#measurement:8` (rank 5, `via=fts`); the
  baseline runs had it at rank 6, outside k=5, and spent the budget's
  second call on the narrowed form. Between the baseline run and this
  sweep the real-repo corpus grew by exactly one memory bullet (the P4.2
  execution-note entry, appended after that run) — enough to jitter the
  bm25 fusion at the score floor and move a rank-6 hit inside k=5. F5 is
  corpus-sensitive rather than guaranteed; P4.3 changed no ranking, and
  the P3 comparative table's naive-shape failure is now corpus-dependent.
  F5 stays a candidate finding.
- **T11 gained one call** (the `review_brief` observation below); verdict
  and evidence identical to the P4.2 run.
- Everything else is identical in verdict and call count: T1 1, T2 1,
  T3 2, T4 5, T5 2, T6 1, T7 1, T8 2, T10 1.

**`review_brief` observation (P4.3).** T11's question is the tool's home
turf: one `review_brief(paths=["src/retry.py", "src/limits.py"])` returned
both files' governing decisions (`#governance:1` link, `#governance:2`
link — superseded never), the symbols with signatures (`retry_call`,
`RateLimiter`, `__init__`, `allow`), and caller splits ("none in the
index" — the fixture calls neither) in a single call, replacing the
`decisions_for` batch. But the brief carries no source, so the compliance
verdict still needed the `file_read` batch — the description's boundary
("For file contents use file_read") held in a live run. Recorded as an
observation, not a rubric replacement: the graded run followed the T11
policy.

Transcripts: `/tmp/opencode/p43/` — `session-b1.txt` (T6/T7/T8-recall/
T10/T11-decisions), `session-b2.txt` (T8 malformed request, T11 `file_read`
batch, `review_brief` observation), `session-b3.txt` (T8 `text_search`,
T5), `session-a1.txt` + `session-a2.txt` (T1/T2/T3/T9 + the reaction
calls), `t4.txt` (stale-driver transcript), `b1–b3/a1/a2.jsonl` (the exact
request batches). Verdicts reproducible by re-running the commands in
"Reproducing" against a fresh `--new-fixture` root.

Gates at ship time: `ruff check .` clean; 220 unit tests OK;
`bench.test_quality` + `bench.test_greptasks` 17 OK; no-embeddings fallback
sim (`PYTHONPATH=/tmp/opencode/nots`) 220 OK (29 skips). Bench metrics:
decisions recall/precision 1.0 (gate 0.80, MRR 0.833), facts
recall/precision/MRR 0.875 (unchanged), code recall/precision 1.0, MRR
0.972 — all green. P4 complete (P4.1 + P4.2 + P4.3).

### 2026-12-09 — P7: fact-side stemming + per-subquestion coverage (Mode B re-run)

Tree: P7 as shipped — `fact_fts` on the porter tokenizer with
`SCHEMA_VERSION` "2" (P7.1), and the subquery split + round-robin interleave
on the fact query path shared by `facts_search` and `recall` (P7.2), on top
of the P5 tree (20-tool surface; P6 remains planned-only). Session B root:
`/tmp/sm-usefulness-vcxr7228` (fresh fixture copy; T4 on its own copy via
`usefulness_stale.py` → `/tmp/sm-usefulness-stale-cy0pzxq0`). Session A
root: the repo itself. Task order per the rubric: T6, T7, T8-recall, T10,
T11-decisions (batch 1); T8 `text_search` + T11 `file_read` batch (batch 2);
T5 (batch 3); session A: T1, T2, T3-recall, T9 batch, then T3's
`text_search` — the agent reacts to each output, as Mode B requires. T10 ran
before any "staging" write. Run-time corpus: the real-repo memory before this
run's records were appended (32 active bullets).

| Task | Verdict | Calls | Evidence |
|---|---|---|---|
| T1 recall one-shot | **PASS** (hard gate) | 1 | one `recall` (its query split into two subqueries): `#semantic-memory:14` (Large-index vector policy) **and** `_rank`/`clear_vector_cache`/`_exceeds_cache_budget` in `semantic_memory/search.py` — the fact side's best held rank 1 through the interleave |
| T2 vocabulary gap | **PASS** | 1 | `recall` returned `#memory-hygiene:3` "facts.add redacts credentials before writing..." with `links: semantic_memory/facts.py`; the code side answered `redact` at `facts.py:42-46` |
| T3 exact env knob | **PASS** | 2 | `recall` fact `#semantic-memory:14` supplies `SEMANTIC_MEMORY_VEC_STREAM_ROWS` (F4 chain); `text_search` pinned `semantic_memory/config.py:71` (11 matches in 5 files — see observations) |
| T4 stale flow | **PASS** | 5 | `usefulness_stale.py` exit 0, verdict `PASS (stale=True guidance=True rebuilt=True fresh=True metrics=True)`: pre-edit `serve ... port=8080` (via=both, sim 0.73); post-edit `[stale: file changed]` + `index_rebuild(path='src/service.py')` guidance; rebuild "1 rebuilt"; post-rebuild `port=9090` + `metrics` at 27-29, no stale marker |
| T5 write/read round trip | **PASS** | 2 | `facts_add` → `#decisions:6` "(2026-12-09) The staging deploy window is Tuesday 14:00 UTC..." — recallable immediately at rank 1 (the chat fact tags along as a weak "deploy" hit, 0.0161); bullet on disk with the date |
| T6 superseded history | **PASS** | 1 | only `#decisions:2` (venv + requirements.txt, "pipenv is not used") as the answer; no "We use pipenv". A governance fact rides along as a weak FTS hit (score 0.0161) — same bounded corpus-growth noise as the P4.2/P4.3 runs |
| T7 fact links | **PASS** | 1 | the compound query split into two subqueries; both expected bullets in one call: `api/service.py` bullet (`#decisions:3`) → `links: ["src/api/service.py"]` (unique suffix); `load_config was refactored` bullet (`#decisions:4`) → **no** links (ambiguous basename, dropped) |
| T8 coverage layer | **PASS** | 2 | `recall` fact `#decisions:5` carrying `links: config/app.yaml` at rank 1; `text_search` → `config/app.yaml:4: log_level: debug`. The query's second clause ("where is it configured") is one content token — where/is/it are stopwords — so the thin-clause guard keeps it a single pass |
| T9 batch call graph + decision | **PASS** (hard gate) | **1** | batch: callers of `search_facts` (20 sites incl. `mcp_server.py:917 _h_facts_search`, `bridge.py:95`, `cli.py:186/207`); the compound facts query split into two subqueries and the interleave returned `#measurement:8` "Recall floor: keep `MIN_VECTOR_SIM` at 0.45" at **rank 2 of the first facts call** — F5 resolved, the narrowed follow-up the baseline runs needed was not made |
| T10 nonsense resistance | **PASS** (hard gate) | 1 | OOV question → both sections empty + `Nothing matches '...' in memory or code`; no `(score` hits; the question carries no compound marker, so the split never arms and the miss guidance survives the stemmed index |
| T11 decision compliance | **PASS** | 2 of 4 | rubric policy: one batch `decisions_for` per file — `src/retry.py` governed by `#governance:1` (exponential backoff), `src/limits.py` by `#governance:2` (rate limiter never bypassed); the superseded fixed-delay bullet is never returned. Second batch: `file_read` both files. Final answer: `retry_call` violates the backoff decision — fixed `time.sleep(1)` between attempts (`retry.py:12`, docstring "one-second pause") — the old behavior the superseded decision described; `RateLimiter.allow` is the single entry point with nothing bypassing it, so `src/limits.py` complies |

Score: **11/11** — all three hard gates pass; T9 is the acceptance-critical
shape change: one call, and `#measurement:8` inside the first facts call.

Observations:

- **T9's interleave is visible in the transcript.** The facts order
  `#semantic-memory:18`, `#measurement:8`, `#semantic-memory:5`,
  `#semantic-memory:21`, `#semantic-memory:1` is round-robin over the two
  subquery rankings (A1, B1, A2, B2, A3), not a merged ranking — the scores
  are non-monotonic. `#measurement:8` arrives via porter ("floors" → "floor")
  and the interleave guarantees its slot: F5's fix is structural, not the
  corpus luck that let the P4.3 sweep pass it at rank 5.
- **The split guards held live.** The T1, T7 and T9 queries each split into
  two subqueries; T8's second clause is too thin (one content token —
  where/is/it are stopwords) and T10's question carries no compound marker,
  so both stay single-pass. No query outside the intended compounds split.
- **T3's `text_search` count moved 14 → 11 matches across 6 → 5 files, and the
  arithmetic is fully traceable.** The missing file is PLAN.md: it carried the
  key until the P5/P6 plan rewrite (HEAD) dropped its 4 mentions (verified
  against the P4.3 ship commit `fff547e`). The remaining +1: the P4.3 entry's
  own T3 line was completed after that run, so the tree carries one more
  mention in `bench/usefulness.md` than the P4.3 run saw (14 + 1 − 4 = 11).
  `memory/` was in `SKIP_DIRS` then as now, so `memory/semantic-memory.md`
  was never walked in any run. This entry mentions the key too — the next run
  sees 12, the same entry-completion jitter the P4.2 → P4.3 delta showed.
- **Bounded noise unchanged:** the fixture's governance facts ride along as
  weak fts hits (0.0161) in T6/T8, the chat fact tags T5's recall (0.0161);
  no expected fact displaced anywhere.

Transcripts: `/tmp/opencode/usefulness-p7/` — `session-b1.txt`
(T6/T7/T8-recall/T10/T11-decisions), `session-b2.txt` (T8 `text_search`,
T11 `file_read` batch), `session-b3.txt` (T5), `session-a1.txt` +
`session-a2.txt` (T1/T2/T3/T9 + T3's `text_search`), `t4.txt`
(stale-driver transcript), `b1–b3/a1/a2.jsonl` (the exact request batches).
Verdicts reproducible by re-running the commands in "Reproducing" against a
fresh `--new-fixture` root.

Gates at ship time: `ruff check .` clean; 269 unit tests OK (1 skipped);
`bench.test_quality` + `bench.test_greptasks` 17 OK; no-embeddings fallback
sim (`PYTHONPATH=/tmp/opencode/nots`) 269 OK (30 skips). Bench metrics:
facts recall/precision 1.0 (was 0.875), MRR 0.927 — the documented delta
against the pre-P3.1 0.9375 level: Q-B "secret redaction before write"
recovers (RR 0.0 → 1.0, `decisions:3` at rank 1 — the porter bridge P7.1 was
for), "keep stale facts out of the index" climbs from outside k (RR 0.0 →
0.333), and the one regression is "memory directory follows cwd" (RR 1.0 →
0.5): `conventions:1` now legitimately stems into the query and takes rank 1,
pushing the expected fact to rank 2 — recall@k/precision@5 stay 1.0, so the
gap is rank order inside the window, not coverage. Facts noise@k 0.383 →
0.435 (reported, not gated — stemming adds legitimate stem-sharing facts to
top-k). decisions recall/precision 1.0 (MRR 0.833), code recall/precision 1.0
(MRR 0.972) — identical to the P4.3 baseline (`sym_fts` untouched); nonsense
0; warm recall p95 4–9 ms across repeated runs (gate < 200 ms; the interleave
adds ≤3 FTS passes over a hundreds-of-rows corpus, measured not assumed).

### 2026-12-30 — P8–P12 sweep (Qwen3 + GPU + markdown sections + async rebuild, Mode B)

Tree: P8–P12 as shipped (HEAD `337638b`) — Qwen3-Embedding-0.6B default with
GPU auto-detect (P10), streaming index writes (P9), light unit tests (P12),
async `index_rebuild` + progress key + staleness note (P11), markdown section
index (P8). 20-tool surface unchanged. Session B root:
`C:\Users\Artem\AppData\Local\Temp\sm-usefulness-p_l_cy5y` (fresh fixture
copy; T4 on its own copy through an ad-hoc async driver — see F6). Session A
root: the repo itself. Task order per the rubric: T6, T7, T8-recall, T10,
T11-decisions (batch 1); T8 `text_search` + T11 `file_read` batch (batch 2);
T5 (batch 3); session A: T1, T2, T3-recall, T9 batch, then T3's
`text_search` — the agent reacts to each output, as Mode B requires. T10 ran
before any "staging" write. Run-time corpus: the real-repo memory before this
entry (38 active bullets, incl. the P9/P11 records).

| Task | Verdict | Calls | Evidence |
|---|---|---|---|
| T1 recall one-shot | **PASS** (hard gate) | 1 | one `recall`: `#semantic-memory:14` (Large-index vector policy) at rank 1 **and** `_rank`/`clear_vector_cache`/`_exceeds_cache_budget` in `semantic_memory/search.py` |
| T2 vocabulary gap | **PASS** | 1 | `recall` returned `#memory-hygiene:3` "facts.add redacts credentials before writing..." with `links: semantic_memory/facts.py`; code side `facts.py:42-46 redact` |
| T3 exact env knob | **PASS** | 2 | `recall` fact `#semantic-memory:14` supplies `SEMANTIC_MEMORY_VEC_STREAM_ROWS` (F4 chain); `text_search` pinned `semantic_memory/config.py:76` (12 matches in 5 files — line moved 71→76 with P2.3-era edits, matches counted as usual) |
| T4 stale flow | **PASS** (async contract; F6) | 5 + polls | ad-hoc driver (`sm_t4_async.py`, outside the repo): pre-edit `serve ... port=8080` (via=both sim 0.74); post-edit `[stale: file changed]` + `index_rebuild(path='src/service.py')` guidance; rebuild acknowledged "index started in background: 1 file(s), mode partial — poll index_stats for progress"; `index_stats` poll showed `indexing: 0/1 files · pid · 0.8s elapsed`, second poll clean (13/13 vectors); post-rebuild `port=9090` fresh, `metrics` at 27-29; step-5 search found `metrics` (sim 0.73). Verdict PASS (stale=True guidance=True started=True fresh=True metrics=True) |
| T5 write/read round trip | **PASS** | 2 | `facts_add` → `#decisions:6` "(2026-12-30) The staging deploy window is Tuesday 14:00 UTC..." at rank 1 (chat fact tags along as weak "deploy" hit, 0.0161); bullet on disk with the date |
| T6 superseded history | **PASS** | 1 | only `#decisions:2` (venv + requirements.txt, "pipenv is not used") as the answer; no "We use pipenv". Governance fact rides along as weak fts hit (0.0161) — bounded corpus noise as every run; the code side now also shows `README.md:1-7 [section]` — P8 markdown visible live |
| T7 fact links | **PASS** | 1 | the compound query split into two subqueries; both expected bullets in one call: `api/service.py` bullet (`#decisions:3`) → `links: ["src/api/service.py"]` (unique suffix); `load_config was refactored` bullet (`#decisions:4`) → **no** links (ambiguous basename, dropped) |
| T8 coverage layer | **PASS** | 2 | `recall` fact `#decisions:5` carrying `links: config/app.yaml` at rank 1; `text_search` → `config/app.yaml:4: log_level: debug` |
| T9 batch call graph + decision | **PASS** (hard gate) | **1** | one `batch`: callers of `search_facts` (19 sites incl. `mcp_server.py:946 _h_facts_search`, `bridge.py:95`, `cli.py:204/225`) + the compound facts query — interleave order `#semantic-memory:18`, `#measurement:8`, `#semantic-memory:5`, `#semantic-memory:21`, `#semantic-memory:1`: `#measurement:8` "Recall floor: keep `MIN_VECTOR_SIM` at 0.45" at rank 2 of the first facts call — the structural P7 guarantee holds on the Qwen3 corpus |
| T10 nonsense resistance | **PASS** (hard gate) | 1 | OOV question → both sections empty + `Nothing matches '...' in memory or code`; no `(score` hits; the markdown-indexed tree changes nothing about OOV resistance |
| T11 decision compliance | **PASS** | 4 of 4 | rubric policy: one batch `decisions_for` per file — `src/retry.py` governed by `#governance:1` (exponential backoff), `src/limits.py` by `#governance:2` (rate limiter never bypassed); the superseded fixed-delay bullet is never returned. Second batch: `file_read` both files. Final answer: `retry_call` violates the backoff decision — fixed `time.sleep(1)` between attempts (`retry.py:12`, docstring "one-second pause"); `RateLimiter.allow` is the single entry point with nothing bypassing it, so `src/limits.py` complies |

Score: **11/11** — all three hard gates pass; every task's call count is
identical to the P7 re-run (T1 1, T2 1, T3 2, T4 5, T5 2, T6 1, T7 1, T8 2,
T9 1, T10 1, T11 4). The P8–P12 machinery changed no ranking outcome.

Observations:

- **F6 — `usefulness_stale.py` is stale against the P11 async contract.**
  The driver's `rebuilt_3` check greps the rebuild response for "rebuilt";
  P11 made `index_rebuild` return "index started in background ... poll
  index_stats" and run in a worker thread, so the driver's immediate
  post-rebuild search ran mid-rebuild and the verdict came back
  FAIL (rebuilt=False fresh=False metrics=False) with the product behaving
  exactly as designed. The ad-hoc async driver (poll `index_stats` until the
  indexing line clears, then re-search) passes on the same fixture: the
  stale marker, the guidance, the progress line and the fresh result are all
  there. This is a harness fix, not a product finding — the driver owes the
  rubric a poll loop (and its call count should note that `index_stats`
  polls are progress reads, not discovery calls; the 5 discovery calls are
  unchanged). **Resolved the same day (owner sign-off):**
  `usefulness_stale.py` now polls `index_stats` until the indexing line
  clears (bounded, 60 s) and grades the async shape ("started in
  background" instead of "rebuilt"); the T4 rubric carries the async note.
  Re-run on the same fixture: verdict PASS (polls=1), transcript
  `t4-fixed.txt`.
- **P8 markdown is live in every session.** Fixture `README.md:1-7
  [section]` rides along in T4/T6 code hits; session A's T1/T2 return
  `README.md`/`PLAN.md` sections alongside code symbols (`PLAN.md:1-887` is
  the file's single H1 extent). Decision docs and registries are now part of
  code search's answer space, and nothing in the rubric regressed on it.
- **P9/P11 are observable in T4's transcript**: the background-start
  acknowledgement, `indexing: 0/1 files · mode partial · pid · 0.8s elapsed`
  from a second connection's `index_stats`, and the `index: 1 stale file —
  consider index_rebuild()` note under results. The async contract is what a
  caller sees, not just what tests pin.
- **Qwen3 lifted the facts metrics without touching the gates' shape**:
  facts recall/precision 1.0 and MRR **1.0** (P7: 0.927); decisions
  1.0/1.0 (MRR 0.833), code 1.0/1.0 (MRR 0.972) unchanged; warm recall p95
  0.0224 s on GPU (gate < 0.20 s). T9's rank-2 interleave survived the model
  swap — the guarantee is structural (per-subquery slots), as designed.
- **Fact text carries the "Decision stream ::" heading prefix** in every hit
  (`facts.py:113`) — pre-existing behaviour, visible in these transcripts;
  the rubric regexes are unaffected. Noted because it reads oddly next to
  older run-log quotes that trimmed it.
- **Bounded noise unchanged**: governance facts ride T6/T8 recalls (0.0161),
  the chat fact tags T5 (0.0161); no expected fact displaced anywhere.

Transcripts: `C:\Users\Artem\AppData\Local\Temp\opencode\usefulness-p8\` —
`session-b1.txt` (T6/T7/T8-recall/T10/T11-decisions), `session-b2.txt`
(T8 `text_search`, T11 `file_read` batch), `session-b3.txt` (T5),
`session-a1.txt` + `session-a2.txt` (T1/T2/T3/T9 + T3's `text_search`),
`t4.txt` (the stale driver's FAIL transcript — F6 evidence), `t4-async.txt`
(the ad-hoc async driver's PASS transcript), `t4-fixed.txt` (the patched
repo driver's PASS transcript), `b1–b3/a1/a2.jsonl` (the exact request
batches), `sm_t4_async.py` (the ad-hoc driver). Verdicts reproducible by
re-running the commands in "Reproducing" against a fresh `--new-fixture`
root (T4 via the repo driver — patched for the async contract).

Gates at run time: `ruff check .` clean; 335 unit tests OK;
`bench.test_quality` + `bench.test_greptasks` 17 OK; bench metrics: facts
recall/precision/MRR 1.0/1.0/1.0 (noise@k 0.435, reported), decisions
1.0/1.0 (MRR 0.833), code 1.0/1.0 (MRR 0.972), warm recall p95 0.0224 s —
all green. P8–P12 complete; F6 patched the same day — no open threads.

### 2026-12-31 — Ad-hoc real-task evaluation: tg-cli identifier-discipline question (grep-first observation)

Not a Mode B rubric run — an owner-requested evaluation of one real harness
question: tg-cli (`D:\Code\probe\tg-cli`) — are `chat_id`/`message_id` and
other identifiers strings everywhere, or are some numbers? The connected MCP
is rooted at this repo, so the engine ran through the CLI `--root`:
index refresh (GPU per owner instruction — `cuda`, 8 files/399 symbols, ORT
node-scatter under basalt's VRAM pressure, run completed) → 11 FTS queries
(`--fast`, `-k 6–8`: `chat_id str/int`, `message_id str/int`, `peer_id`,
`user_id`, `isinstance …`, a convert-prose query) → verification greps and
reads. The owner then asked for an honest comparison: would plain ripgrep
have been easier / cheaper / faster / more exhaustive?

Findings:

- **The decisive evidence came from grep+read, not from the queries**: the
  governing convention is a docstring — `_id_str` (agentd_updates.py:73,
  "решение владельца 2026-12-19: все ID … строковые значения; приведение
  один раз на границе") — found via a grep for the update-dict construction;
  the schemas (`chats.chat_id TEXT`, `sessions.chat_id TEXT`,
  `chat_history.chat_id TEXT` + `message_id INTEGER`) via one `CREATE TABLE`
  grep; the conversion census (`int(message_id)`/`str(chat_id)` sites) via
  one regex (40 matches, truncated at the limit).
- **What semantic-memory did contribute**: (a) the design registry —
  PROPOSALS.md sections п107/п170/п171 surfaced from the `peer_id` query
  (P8's markdown index makes decision registries searchable by section
  title; п171's title alone told the synthetic-chat_id-0 story); (b) a
  curated entry-point map with line ranges (`_chat_id_arg`, `_fwd_peer_id`,
  `UserApi._peer`, `ChatHistoryStore.record/has`) — curation raw grep lacks.
- **The four axes, honestly**: simpler without semantic-memory — yes,
  literal-discipline questions are grep territory; tokens — ~1.5–2× the
  grep path (11 verbose query outputs; scores 0.012–0.016 — bm25
  token-co-occurrence is a weak signal for this class); speed — grep-first
  wins (~30–60 s vs ~1.5–2.5 min incl. refresh; a cold repo would add a full
  index build to semantic-memory's side); exhaustiveness — grep enumerates,
  FTS top-k slices, and the symbol index does not track variables/params at
  all, so "all sites" questions are text_search/ripgrep territory. The CLI
  has no text_search (MCP-only, and MCP is rooted elsewhere) — a real gap
  for this query class.
- **Not exhaustive with semantic-memory alone**: `_id_str` was found by
  grep; top-k truncates; FTS requires token co-occurrence in the same
  symbol's indexed text. The final answer was a combination: semantic-memory
  (territory + design context) → grep (exhaustive lists) → read (sources).
- **Consistent with the project's own measurements** (memory: literal
  questions 10/12 for both tools, paraphrased 4/5 vs 0/5): literal-
  discipline question → grep-first; semantic-memory = discovery + design
  registry. Its value concentrates where the question is paraphrased, the
  repo is unfamiliar, or the design registry matters.
- Side notes: P15 ephemeral was live in the MCP server during the session
  (`embedMode: ephemeral`, `gpu: idle`; the repo's own full re-index — 85
  files/1177 symbols — ran inside a VRAM window). tg-cli's index was 7
  files stale before the refresh; the freshness machinery surfaced it.
