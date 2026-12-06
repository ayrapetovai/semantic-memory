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
| `memory/decisions.md` | 5 active bullets incl. one `superseded` pipenv bullet, a bullet naming `api/service.py`, one naming bare `service.py` |
| `memory/chat.md` | a noise topic present in `topics_list` |
| `config/app.yaml` | a knob (`log_level: debug`) that only `text_search` can reach — the coverage layer |
| `requirements.txt`, `README.md` | realism; the venv fact references requirements.txt |

## Tasks

Grading reads the concatenated tool outputs + final answer. `mustContain` /
`mustNotContain` are regexes. "Structural" checks inspect the JSON form.
The agent may use any of the 18 tools; the task text is all it gets.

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

### Session B — fixture (run in this order: T6, T7, T8, T10, T4, T5)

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
   for `src/service.py`.
- mustContain: `stale`, `index_rebuild`, `metrics`
- maxCalls: 5

**T5 — write/read round trip.**
`facts_add` the text *"The staging deploy window is Tuesday 14:00 UTC,
coordinated with the platform team."* (topic `decisions`), then `recall`
"staging deploy window".
- mustContain: `Tuesday 14:00` and `#decisions:\d+`; the bullet lands in
  `memory/decisions.md` with a date
- maxCalls: 2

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
- **F2 — fact links never resolve for non-code files (T7 observation).**
  `LINK_EXTS` advertises yaml/toml/json/md/txt, but the `file` table only
  holds code-indexed files (0 yaml rows in the fixture DB), so a bullet naming
  `config/app.yaml` links to nothing. The resolver's extension list is wider
  than the index it queries.
- **F3 — staleness is a long-lived-session phenomenon (T4, protocol).**
  Every fresh server process refreshes the index when it opens the database,
  so a per-batch/per-process restart hides the stale marker entirely (the
  first post-edit search already returns fresh content and `index_rebuild`
  reports "no changes"). Not a bug — it matches the documented design — but
  the test protocol must keep one process alive across the edit, which is why
  `bench/usefulness_stale.py` exists.
- **F4 — unknown exact keys bootstrap in two steps (T3, minor).**
  `code_search` cannot find a module-level env constant (assignments are not
  symbols); it returned the streaming *functions* but not the knob's name or
  location. The working chain: the P2.3 fact supplies
  `SEMANTIC_MEMORY_VEC_STREAM_ROWS`, then `text_search` pins
  `config.py:71`. Consistent with the documented division (exact config keys
  belong to `text_search`), but the name has to come from memory first.
- Fixture lesson (not a product issue): the superseded marker lives **inside
  the date prefix** — `- (2026-01-01, superseded 2026-11-15) text`. A marker
  appended to the body is parsed as active text and gets indexed (the first
  run of T6 failed on exactly this).
- Post-run fixture touch-up: `tests/test_service.py` now defines its crowding
  doubles inline (self-contained, `ruff`-clean) instead of calling names it
  never imports. The crowding semantics and every task verdict are unchanged.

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