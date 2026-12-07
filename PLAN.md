# Semantic-memory MCP — plan

## P4 — decision verification (planned 2026-12-07)

### Purpose and provenance

The project goal, restated 2026-12-07: provide a search mechanism for LLMs
that helps (1) refactor code, (2) validate code sanity against the recorded
behavioral decisions, and (3) improve code review. P4 is the decision-
verification track, chosen first because the decision stream (`memory/*.md`)
is the project's differentiating asset: grep and symbol-index tools have no
equivalent of "what did this project decide, and does the code still honor
it?".

Planning decisions locked in the 2026-12-07 discussion:

- P4 covers P4.1 + P4.2 + P4.3 in one phase.
- `decisions_for` ships as a new tool (the 19th), not a `facts_search`
  parameter — "what governs this file?" is a distinct question an LLM should
  be able to ask directly.
- `review_brief` defaults to a dedicated tool (the 20th; precedent: `recall`
  shipped precisely as a composition tool). The zero-new-tool alternative —
  a documented `batch` recipe — is open for veto before implementation
  starts.
- Deferred by decision, not oversight: drift alerts on edit (plugin-protocol
  churn), invariant tagging (bullet-convention change), CLI `review --diff`
  (diff parsing), FTS stemming, F5 per-subquestion coverage.

P3 is complete (10/10 usefulness re-run; final verification `d6b8653`). Its
full plan, findings table and execution notes are preserved below this plan —
they are the permanent record of the P3 design decisions, including the
rejected collision rule.

### Carried over from P3

- **F5 stays a `candidate`** (findings table below): one-shot recall no
  longer returns both halves of a compound "who X and why Y" question after
  corpus growth; the task's second call recovers it. Future direction:
  per-subquestion coverage. Not P4 scope — P4.2's T11 is deliberately a
  single-decision task.
- Gates and constraints (unchanged): `.venv/bin/python` for everything;
  `ruff check .` is the gate; unittest discover + `bench.test_quality` +
  `bench.test_greptasks` + the no-embeddings fallback sim; bounded output;
  no legacy shims; commit artifacts locally, do not push unless asked;
  `memory/` is gitignored — decision-stream entries go there locally only.
- Baselines at P4 start: 209 unit tests OK; bench facts 0.875/0.875/0.875
  (gate 0.80), code 1.0/1.0/0.972 (gates 0.85/0.60); fallback sim 29 skips;
  README lists 18 tools.

### P4.1 — `decisions_for` (the 19th tool)

#### Problem

Fact links are one-way and query-time: `search.fact_links` resolves the path
tokens of a fact into files/symbols, so "which decisions speak about X" is
only answerable by searching the fact text semantically (`recall` /
`facts_search`). There is no first-class inversion — "which decisions govern
this file or symbol?" — which is the core query of behavioral sanity checking
and code review. The pieces exist: `fact_links` / `_file_link` / `_fs_link`
resolve tokens under P3.2 semantics, the parser excludes superseded/archived
bullets, and `sym` maps a symbol to its owning file.

#### Change

- **`semantic_memory/search.py`**: new `decisions_for(con, path=None,
  symbol=None, k=...)`. Iterate active facts; for each, resolve its links with
  the existing `_file_link`/`_fs_link` machinery (P3.2 semantics: exact path,
  unique suffix, case-insensitive quals, ambiguous or unresolvable → no
  link). A fact governs a file when a resolved link equals the file, or the
  fact names the file path / the symbol's qual as a token (case-insensitive,
  reusing the dotted-qual matching). Symbol route: resolve the symbol to its
  owning file via `sym`, then apply the same matching.
- **Query-time, no schema bump** (the P3.2 precedent): no stored link table.
  Cost is O(active facts) per call — trivial at the current corpus size
  (~80 facts); revisit persistence only if a later phase (drift alerts) needs
  it hot.
- **`semantic_memory/mcp_server.py`**: `decisions_for` handler following the
  read-tool conventions (`format: "json"` accepted), with a boundary-stating
  description (P1.2 culture): decisions governing a file or symbol — not
  general fact search; superseded/archived bullets are excluded; a file with
  no governing decision is a real answer, reported as miss guidance (the P3.1
  principle: an empty result is a signal, not a failure).
- **Owed with the step**: README module map + tools list (18 → 19, add the
  name), CHANGELOG, the schema test that pins tool descriptions, any
  tool-count pin.

#### Considered and rejected

- **Stored `fact_file` table at rebuild time.** Hotter lookup, but it changes
  schema and rebuild semantics, and links would go stale when files move —
  P3.2 deliberately kept resolution query-time for that reason. Revisit if
  drift alerts need it.
- **A `forFile` parameter on `facts_search`.** No new tool, but it overloads
  a semantic-search tool with an exact-linkage query and buries the boundary;
  the tool shape was settled in the 2026-12-07 discussion.

#### Acceptance criteria

- A fixture bullet linking a code file returns for that file via
  `decisions_for(path=...)` — text and JSON views; a non-code path
  (`config/app.yaml`-style, P3.2 `_fs_link`) governs the same way.
- Superseded and archived bullets are never returned.
- Ambiguous or missing tokens govern nothing (P3.2 semantics preserved);
  existing code links are unchanged.
- `decisions_for(symbol=...)` returns the facts for the symbol's file plus
  facts naming its qual (case-insensitive).
- A file with no governing decision returns the miss guidance, not silence.
- Unit tests pin every bullet above; the schema/tool-count tests are updated.

#### Execution note (2026-12-07, shipped)

Shipped as specified, with one refinement settled during implementation:
the mention route requires the token to resolve under the P3.2 rules
(`_file_link(tok) is not None`), so ambiguous bare names and dead paths
govern nothing by construction — the criterion holds positively, not by
exclusion. Mention tokenization is broader than `_FACT_PATH_RE`
(`[\w./-]+`, `./`-stripped, trailing dots removed) so extensionless paths
and case variants are covered; the qual route masks path tokens first,
exactly as `fact_links` does. With both arguments the symbol is resolved
via `symbol_by_name(path_filter=...)` (narrowed) and the file and symbol
governances union. The handler renders `#topic:num (via) text (added)`
lines plus `... N more; raise k.`; miss guidance distinguishes
not-on-disk/not-indexed ("No such file ... index_rebuild") from
known-but-ungoverned ("a real answer ... facts_add"), and reuses
`_fmt_miss` only for symbols that are not indexed. `DecisionsForTest`:
+6 tests on the RecallTest fixture pattern (own `MEMORY_DIR` + own DB;
two `service.py` files make the bare basename ambiguous). Gates: ruff
clean, 215 unit OK, bench 16 OK (metrics identical to baseline),
fallback sim 215 OK (29 skips). Docs: README (count 18 → 19, tools list,
boundary sentence, `decisions_for` paragraph, practical split),
CHANGELOG bullet.

### P4.2 — compliance validation (offline gate + Mode B T11)

#### Problem

A tool without proof of use is the P3 anti-pattern: every feature ships with
a gate (greptasks for search, usefulness Mode B for agent workflows).
"Validate code sanity against behavioral decisions" needs both layers: a
deterministic retrieval gate for `decisions_for`, and an in-session task
proving an LLM can actually run a compliance check with it.

#### Change

- **Offline gate**: a `decisions_for` group in the facts bench
  (`bench/test_quality.py`) — fixture-driven "which decisions govern file X?"
  queries with known governing facts; recall@k / precision@k thresholds
  alongside the existing facts metrics (gate floor stays 0.80).
- **Mode B T11**: a new scenario in `bench/usefulness.md` — fixture decisions
  (e.g. "the rate limiter must never be bypassed", "retries use exponential
  backoff") against fixture code with a planted violation. Rubric: the
  session surfaces the governing decision via `decisions_for` and correctly
  flags the violation; clean code passes. Run on a fresh fixture root
  (`bench/usefulness_session.py --new-fixture`; never reuse the stale T10
  roots), T4 stays driven by `bench/usefulness_stale.py`, run-log entry owed
  in `bench/usefulness.md`.
- **Open item (decide at implementation start)**: extend
  `bench/fixtures/usefulness_root/` with a new topic file (default — one
  scenario document, T1–T11) or ship a standalone fixture.

#### Acceptance criteria

- The offline gate is green at its threshold with the existing facts metrics
  unchanged.
- T11 PASSes on a fresh fixture run: the planted violation is flagged with
  its governing decision cited; clean code passes; T1–T10 keep their evidence.

#### Execution note (2026-12-07, shipped)

Shipped as specified. Open item resolved: the plan's default won —
`bench/fixtures/usefulness_root/` gained `memory/governance.md` (backoff +
never-bypass bullets, one superseded fixed-delay trap) plus `src/retry.py`
(planted violation: `retry_call` sleeps a fixed second) and `src/limits.py`
(clean: `RateLimiter.allow`). `memory/decisions.md` stays untouched — T5
pins `#decisions:6` after `facts_add`, and the governance vocabulary avoids
the T6–T8/T10 question space so the fixture growth cannot move those
verdicts. Offline gate: `bench/fixtures/facts_topics/governance.md` + a
`decisions` group in `queries.json` (three path queries, two symbol
queries incl. the qual-only `RankCache.forget`, one dead-path trap
governing nothing, the superseded bullet never indexed — `num` slots are
consumed by superseded bullets, so expectations account for that);
`test_decisions_for_gate` at the same 0.80 floor, measured 1.00/1.00 with
facts unchanged at 0.875/0.875/0.875 (facts noise@k moved 0.333 → 0.383 —
reported, not gated). Mode B: T11 ran on a fresh `--new-fixture` root,
PASS in 2 of 4 budgeted calls (one `decisions_for` batch, one `file_read`
batch); fixture-side regression T5–T8/T10 and T4 re-verified, session A
T1–T3/T9 re-verified on the repo — 11/11, all three hard gates. F5 shape
recurred a third time (T9's compound query misses `#measurement:8`; the
narrowed follow-up recovers it at rank 2) — unchanged by P4, P4.3's final
sweep re-measures. Run-log entry in `bench/usefulness.md` with transcripts
under `/tmp/opencode/p42/`. Gates: ruff clean, 215 unit OK, bench 17 OK,
fallback sim 215 OK (29 skips). README measurement sentence refreshed
(facts 0.94 → 0.875 measured, `decisions_for` 1.00 added).

### P4.3 — `review_brief` (the 20th tool)

#### Problem

A reviewer needs per file: what changed, who calls it, which decisions govern
it, whether the index is fresh — today that is five calls (`symbol`,
`callers`, `decisions_for`, `index_stats`, `file_outline`) composed by hand.
The composition is exactly what this project automates elsewhere (`recall`
fuses facts + code; `batch` fuses calls).

#### Change

- `review_brief(paths=[...])`: per file — touched symbols with signatures
  (`sym.sig`), callers split tests vs source (call graph + the existing
  `--scope` logic), governing decisions (P4.1), freshness warnings
  (`freshness.py`). Bounded compact output; JSON view.
- Dedicated tool by default (the locked decision); the batch-recipe
  alternative is recorded, with user veto possible before implementation
  starts.
- **Out of scope (P5)**: diff parsing and CLI `review --diff` — the caller
  passes the touched files it got from git itself.

#### Acceptance criteria

- Reviewing two fixture files returns symbols + signatures, callers with the
  tests/source split, governing decisions, and freshness state — text and
  JSON.
- Output stays bounded for a large path list (cap decided at implementation;
  stated in the tool description).
- README/CHANGELOG/schema tests updated (tool count 20).

#### Execution note (2026-12-07, shipped)

Shipped as specified, as the 20th tool and as a dedicated tool (the
batch-recipe veto window closed before implementation; the instruction
locked it in). Caps, all stated in the tool description: 10 paths per call
(duplicates collapsed, `omittedPaths` counts the rest), 15 symbols per
file, 6 call sites per symbol, 3 decisions per file — overflow lines point
at `file_outline`/`decisions_for` with the count dropped. New
`search.review_callers(con, qual, k)` matches a symbol by qual and bare
name in one query: a method call records the receiver's "qual" (e.g.
`self.load()` inside the class), so a single-column match misses it; one
row per call site, no freshness annotation (the brief carries file-level
freshness). The handler `_h_review_brief` composes per file: symbol rows
with signatures (`sym.sig`), callers split tests vs source through
`config.is_test_path` (the shared `TEST_PATH_RE`), governing decisions via
`search.decisions_for`'s path route (qual-only bullets stay with
`decisions_for(symbol=...)` — the semantics the P4.2 offline gate locks),
freshness via `freshness.file_state`/`stale_report` with the
`index_rebuild` step, and miss guidance for not-indexed vs no-symbol vs
ungoverned. The JSON view mirrors the same data (`paths`/`files`/
`stale`/`omittedPaths`). Tests: `ReviewBriefTest` +5 — own
`MEMORY_DIR`/DB fixture per the isolation convention, and a `chdir` for
freshness (root is the process cwd by design, the pattern
`tests/test_freshness.py` uses); tool-count pin 19→20; the boundary test
pins the description phrases. README: count/list/boundary/`review_brief`
paragraph/practical split; the threshold list gains the P4.2
`decisions_for` gate (0.80) it had been missing. Gates: ruff clean, 220
unit OK (215+5), bench 17 OK (code 1.0/1.0/0.972, decisions 1.0/1.0
recall/precision — mrr 0.833, facts 0.875 unchanged), fallback sim 220 OK
(29 skips). Final verification sweep: run-log entry in
`bench/usefulness.md`.

### Implementation order

1. **P4.1** — `decisions_for` (search + handler + README/CHANGELOG/schema
   owed) + tests → gates.
2. **P4.2** — offline gate + T11 fixture and rubric + Mode B run + run-log
   entry → gates.
3. **P4.3** — `review_brief` + tests + owed docs → gates → final verification
   sweep (full gates + usefulness re-run including T11) + memory facts +
   local commit.

### Non-goals (deferred by decision)

- Drift alerts on edit (plugin injects "your edit touched governed code") —
  plugin-protocol churn (`index.ts`/`bridges.mjs` + `tests/plugin/`); its own
  phase after P4 proves `decisions_for`.
- Invariant tagging ("must never" vs. soft preferences) — bullet-convention
  change; own discussion once the compliance rubric shows what it needs.
- CLI `review --diff` and diff parsing.
- FTS stemming and F5 per-subquestion coverage (infrastructure phases; F5
  stays a candidate).
- No schema bump in P4.1 (query-time link resolution).

### Gates and verification

```bash
.venv/bin/ruff check .
.venv/bin/python -m unittest discover -s tests -p "test_*.py"
.venv/bin/python -m unittest bench.test_quality bench.test_greptasks
# no-embeddings fallback sim (per bench/usefulness.md repro steps)
.venv/bin/python bench/usefulness_stale.py          # T4 driver, must print PASS
```

Then the usefulness bench re-run per `bench/usefulness.md` "Reproducing":
T11 must PASS (the new hard task), T10's flip must hold, T1/T9 hard gates
must keep passing. The run-log entry records verdicts, call counts and
transcript diffs against the 2026-12-06 baseline.

---

# P3 — findings fix plan (complete, shipped 2026-12-06)

## Purpose and provenance

This plan replaces the P0–P2 improvement plan completely. Every P0–P2 item is
done and closed (the old text lives in git history; the last full version is at
`906556f`). What remains is the output of the 2026-12-06 Mode B usefulness bench
(`bench/usefulness.md`): 9/10 tasks PASS, one hard gate (T10) failed, and three
secondary findings. This plan fixes those findings and nothing else.

Source run: the assistant acted as the agent, answered ten realistic developer
questions through the MCP server over stdio JSON-RPC only, and graded the
evidence against per-task rubrics. Full transcripts, rubrics and repro steps:
`bench/usefulness.md`.

## Findings

| ID | Severity | Finding | Phase |
|---|---|---|---|
| F1 | hard gate (T10 FAIL) | No floor on the FTS side: a fully OOV natural-language question returns low-score stopword-OR hits instead of miss guidance | P3.1 (done) |
| F2 | minor (T7 observation) | Fact links never resolve for non-code files: `LINK_EXTS` advertises yaml/toml/json/md/... but `_file_link` queries only the code-indexed `file` table | P3.2 (done) |
| F3 | protocol note (T4) | Staleness is a long-lived-session phenomenon: `open_db` refreshes the index on process start, so per-process restarts hide the stale marker entirely. Not a bug — matches the documented design | P3.3 (done) |
| F4 | minor (T3) | Unknown exact keys bootstrap in two steps: module-level env constants are not symbols, so `code_search` cannot find `SEMANTIC_MEMORY_VEC_STREAM_ROWS` at `config.py:71`; the working chain is fact → `text_search` | P3.4 (done) |
| F5 | note (T9, corpus effect) | One-shot recall no longer returns both halves of a compound "who X and why Y" question: the "why" fact (`#measurement:8`) ranks 6th against the default k=5 after corpus growth. A/B-proven independent of P3.1 (identical ranking with filtering on/off); the task's second call recovers it. Future direction: per-subquestion coverage | candidate |

## Carried-over constraints

- `.venv/bin/python` for everything; `ruff check .` is the gate (not `ruff format`).
- Test gates: `.venv/bin/python -m unittest discover -s tests -p "test_*.py"`,
  `bench.test_quality`, `bench.test_greptasks`, and the no-embeddings fallback sim.
- Default compact behavior preserved; any added output stays bounded.
- No legacy compatibility code or shims.
- P2.3 deferrals stay accepted (ANN behind the `vec` extra; env-knob defaults keep
  fresh installs on the legacy path). Do not re-litigate.
- Commit artifacts locally; do not push unless asked. `memory/semantic-memory.md`
  is gitignored — decision-stream entries go there locally only.

## P3.1 — lexical noise floor (F1)

### Problem

T10 asked `recall` a fully out-of-vocabulary question ("When is the flamingo
carousel migrating to staging?") and got 5 facts + 4 code hits at scores
~0.015, all `via=fts`, instead of the `Nothing matches ... rephrase` guidance.
This is exactly the "false confidence from unsupported results" the success
metrics want to avoid.

Mechanism, in the current code:

- `search.query_tokens` (`semantic_memory/search.py:33`) keeps every token of
  length > 1 — `TOKEN_RE` has no stopword filtering, so `is`/`the`/`to` from the
  question stay as query terms.
- `search._fts` (`semantic_memory/search.py:68`) builds `" OR "`-joined quoted
  tokens: one shared stopword is enough to make a row a hit, and bm25 only
  orders them.
- The relevance floors (`config.MIN_VECTOR_SIM`, `MIN_VECTOR_STRONG_SIM`) gate
  the *vector* branch only. FTS hits are never filtered, on either the fact or
  the symbol side.
- `_h_recall` (`semantic_memory/mcp_server.py:867`) emits miss guidance only
  when both sides come back empty — with stopword hits they never do.
- The existing guard `tests/test_search_quality.py::test_nonsense_query_returns_nothing`
  passes because its queries are pure OOV gibberish (`asdkjhasd qwerty`) with no
  stopwords in the corpus. Natural-language questions slip through it.

### Change

Two small, deterministic changes in `semantic_memory/search.py`; no new tools,
arguments or env knobs.

1. **Stopword filtering in `query_tokens`.** A small curated frozenset of common
   English function and question words (`is`, `the`, `to`, `of`, `and`, `or`,
   `in`, `on`, `for`, `with`, `when`, `where`, `what`, `why`, `how`, `does`,
   `do`, `did`, `are`, `was`, `were`, `be`, `it`, `its`, `this`, `that`, ...)
   applied to the final token list, after `split_identifiers`. If filtering
   empties the list, fall back to the unfiltered tokens so a literal query for a
   stopword still works. Keeps the list deliberately small and stable; no
   configuration.

2. **Single-content-token collision rule (the load-bearing fix).** When a query
   has 3 or more distinct content tokens, an FTS-only hit (no vector support,
   i.e. `via == "fts"`) must share at least 2 distinct content tokens with the
   hit's own text, or it is dropped. Hit text is tokenized with the same
   `query_tokens` machinery, so `load_config` in a bullet matches a `load_config`
   query token. The rule is implemented as a post-filter at the fusion seam of
   `search_facts` and `search_symbols` (where row text is already fetched),
   before `k` truncation, so it applies identically to the embedding branch and
   to the `_fts_count` fallback used when embeddings are unavailable.
   Vector-supported hits (`via == "both"`) are exempt — the vector side already
   has its own floors — and the rule is inert for queries with fewer than 3
   content tokens, so single-token and two-token queries behave exactly as today.

Because the fix sits in the shared search seam, `recall`, `facts_search` and
`code_search` all benefit; with both sides empty, `_h_recall`'s existing
`Nothing matches %r in memory or code — rephrase, ...` guidance fires, which is
the T10 acceptance.

Note one intentional side effect: `query_tokens` also feeds the `query_words`
intersection in the vec-only strong-sim check (`search_facts`,
`search_symbols`). Stopword filtering removes spurious shared tokens there, so
slightly more vec-only hits will be subject to `MIN_VECTOR_STRONG_SIM` — the
same noise-reduction direction, and the existing quality tests pin it.

### Considered and rejected

- **bm25 score floor.** bm25 scale depends on corpus size and term frequency;
  an absolute threshold would need per-repo calibration, and the fused `score`
  an LLM sees is RRF rank fusion, not confidence. The collision rule needs no
  calibration.
- **Weak-evidence banner** (keep hits, mark them weak). Keeps the noise in every
  answer and pays token cost on every call; contradicts the established
  principle that an empty result is a real signal. Revisit only if the collision
  rule proves too aggressive in practice.
- **Scoping the fix to `recall` only.** The same noise reaches `facts_search`
  and `code_search`; fixing the shared seam keeps the tools consistent.

### Acceptance criteria

- The T10 query against the usefulness fixture returns no facts and no code
  hits; `recall` emits the `Nothing matches` guidance (T10 flips to PASS).
- New tests in `tests/test_search_quality.py` pin the behavior: a
  natural-language nonsense query (stopwords + OOV content words) returns
  nothing from `search_facts` and from the symbol path; a 1-token and a 2-token
  query are unaffected by the collision rule.
- Exact-identifier behavior is unchanged: token queries containing
  `load_config`-style identifiers still hit; an all-stopword query falls back to
  the raw tokens rather than returning nothing new.
- `bench.test_quality` and `bench.test_greptasks` stay green (their queries are
  exact-token or single/double-token, where the rule is inert).
- Usefulness re-run: T10 PASS, and T1/T2/T3/T8/T9 keep their evidence.

### Fallback

If a bench gate regresses because a legitimate answer matched exactly one of
many content tokens: restrict the collision rule to `recall`'s merge, or raise
the content-token threshold that arms it from 3 to 4. Stopword filtering stays
in all cases — it is a pure ranking improvement.

### Execution note (2026-12-06, shipped)

Shipped as **stopword filtering only**. The collision rule (change 2) was
implemented, passed every gate, and then dropped before commit:

- It contributed nothing to the very gate it targeted. Measured against the
  usefulness fixture: T10's post-filter FTS query is empty by construction, and
  no fixture vector scores above 0.3 against the question — both branches are
  silent on their own, so the `Nothing matches` guidance fires without the
  rule.
- It dropped legitimate answers. Q-A "memory directory follows cwd" (4 content
  tokens, shares only "cwd"; vec 0.306 < `MIN_VECTOR_SIM` 0.45) vanished, and
  so did T9's recall-floor fact `#measurement:8` (7 content tokens, shares only
  "keep" — "floors" ≠ "floor" in exact-token FTS). Neither fallback rescues
  either case: recall-only scoping still drops both inside `recall` itself, and
  any arming threshold ≤ 7 still arms on T1/T9's 7-token questions.
- Root cause: exact-token FTS has no stemming, so prose questions routinely
  share exactly one token form with their answer ("floors"/"floor",
  "secrets"/"secret", "redaction"/"redacted"). The "≥2 shared content tokens"
  premise does not hold for natural language over exact-token matching.

Two companion changes were needed to make the acceptance criteria true:

- `_h_recall` emitted `Nothing matches ...` only into the JSON payload; the
  default text view (what the model reads) showed the two "none" lines without
  it. The message now also goes into the text parts, pinned by
  `tests/test_semantic_memory.py::test_recall_miss_and_missing_query`.
- "T1/T2/T3/T8/T9 keep their evidence": T1/T2/T3/T8 kept their one-shot
  evidence; T9's one-shot facts half misses `#measurement:8` by one rank
  (rank 6 vs k=5) — an A/B with filtering on/off on the same corpus produces
  the identical ranking, proving corpus growth (finding F5), not P3.1. The
  task's second call recovers the evidence; the re-run scores 10/10. Full
  evidence in `bench/usefulness.md` (P3.1 re-run findings + run log).

Observed trade-off: facts bench recall/precision/MRR 0.9375 → 0.875 (gate
0.80, green). Q-B "secret redaction before write" loses its only surviving
FTS bridge ("before" is a stopword; "secret"/"redaction" do not match
"secrets"/"redacted" without stemming), so its fact becomes vec-only at 0.636 <
`MIN_VECTOR_STRONG_SIM` 0.70 and drops. That is the strong-sim direction the
Change section's side-effect note anticipated; the real fix is FTS
analysis/stemming, not stopword tuning.

## P3.2 — honest fact links for non-code files (F2)

### Problem

`search.LINK_EXTS` (`semantic_memory/search.py:24`) advertises `md`, `toml`,
`yaml`, `yml`, `json`, `ini`, `cfg`, `sh`, `sql`, `html`, `css`, `txt` and more,
and `fact_links` resolves path-like tokens through `_file_link`
(`semantic_memory/search.py:344`) — which queries the `file` table only. That
table holds code-indexed files exclusively (`config.CODE_EXT` languages), so a
bullet naming `config/app.yaml` links to nothing: the fixture DB had 0 yaml rows
while the resolver's extension list is wider than the index it queries. The T7
run observed exactly this (`config/app.yaml` mention → no link).

### Change

Keep query-time resolution and the no-schema-change property; widen *what the
resolver can see*, not what the index stores.

- In `_file_link`, when the token's extension is not a code-indexed extension
  (or the `file` table lookup misses), fall back to a filesystem existence
  check: resolve the token as a root-relative path under
  `db.meta_get(con, "root")`, gated by the same cheap rules the code walk uses —
  first path segment not in `config.SKIP_DIRS`, no hidden segment, suffix not in
  `config.SKIP_SUFFIXES`. On a hit, return the root-relative path with `/`
  separators. Cost: one `os.path.isfile` per unresolved non-code token; no walk.
- v1 is exact-path only. A bare non-code basename (`app.yaml` with no directory)
  stays unresolved — it is ambiguous by the same standard that drops ambiguous
  code basenames, and unique-suffix resolution would need a walk per hit.
  Optional follow-up (not in this plan's acceptance): a bounded unique-suffix
  walk reusing `textsearch`'s ignore gates, memoized per query.
- Update the `LINK_EXTS` comment and the `fact_links` docstring to state the
  split: code extensions resolve against the index table first, non-code
  extensions against the filesystem; both drop whatever they cannot resolve.

### Considered and rejected

- **Narrow `LINK_EXTS` to `CODE_EXT`.** Honest, but kills the advertised
  config/doc linking — the fixture's `config/app.yaml` pattern (T7/T8) would
  never link, contradicting the P2.4 documentation.
- **Index non-code files as path-only rows in `file`.** Blurs the P1.1 boundary
  ("the symbol index stays narrow; text_search is the coverage layer") and
  changes schema and rebuild semantics for a link-resolution nicety.

### Acceptance criteria

- A fixture bullet `The app reads its log level from config/app.yaml.` yields
  `links: ["config/app.yaml"]` in `facts_search`/`recall` output (JSON and the
  `links:` line of the compact form).
- Missing, ignored (`SKIP_DIRS`, hidden) and non-existent non-code paths still
  drop — no phantom links; code-file links are unchanged (table-first ordering
  preserved, exact-then-unique-suffix semantics untouched).
- Resolution adds no per-hit walk: exact-path stat only.
- Unit tests: non-code exact path resolves; ambiguous/missing/ignored paths
  drop; code links regression-tested unchanged.
- `bench.test_quality`, `bench.test_greptasks`, full unittest green; the
  usefulness re-run flips the T7 observation (`config/app.yaml` now links).

### Execution note (2026-12-06, shipped)

Shipped as specified. `_file_link` dispatches on the extension: code
extensions resolve against the `file` table exactly as before (table-first,
exact-then-unique-suffix); non-code extensions go to `_fs_link`, an exact-path
existence check under the recorded project root (`db.meta_get(con, "root")`),
gated by the code walk's directory rules (SKIP_DIRS segments, hidden
directories outside ALLOW_DOT_DIRS) plus the SKIP_SUFFIXES check and
`config.safe_path` for `..`/symlink escapes. One stat per unresolved
non-code token, no walk. Bare non-code basenames stay unresolved (v1,
exact-path only). The `LINK_EXTS` comment and `fact_links` docstring state
the split; the `facts_search` tool description no longer claims links go
"into the code index" (they go to the files and symbols a bullet names).

Two clarifications worth recording:

- Unresolved code-extension tokens deliberately get **no** filesystem
  fallback: the acceptance criterion "code-file links are unchanged" is read
  strictly, and the resolver's contract for code is "links follow the index
  state" — a file that exists but is not indexed (coverage globs, too large,
  added after the last rebuild) does not link. Pinned by test.
- The fact-path regex (`\b[\w./-]+\.(ext)\b`) cannot capture a leading dot —
  `\b` does not hold between a space and `.` — so `.github/workflows/ci.yaml`
  in a bullet extracts as `github/workflows/ci.yaml`, and `../x.yaml` as a
  bare basename (dropped by the exact-path rule anyway). Dot-directories
  therefore only ever appear mid-token; the ALLOW_DOT_DIRS mirror still
  matters for `src/.opencode/...`-shaped paths and is pinned by test.

Verified on a fresh fixture copy through `bench/usefulness_session.py
--new-fixture`: T7's query returns the `config/app.yaml` bullet **with**
`links: ["config/app.yaml"]` (the F2 observation flips), while T7's
structural requirements hold — the `api/service.py` bullet still resolves via
unique suffix and the ambiguous `load_config` bullet still carries no links.
Gates: ruff clean; 205 unit tests OK (+2); bench gates 16 OK; fallback sim
205 OK (29 skips).

## P3.3 — staleness is session-scoped (F3, documentation only)

### Finding

Every fresh server process refreshes the index when it opens the database
(`open_db`), so a per-batch/per-process test harness hides the stale marker
entirely: the first post-edit search already returns fresh content and
`index_rebuild` reports "no changes". The stale marker and its
`index_rebuild(path="...")` guidance are a long-lived-session feature, which is
exactly the MCP deployment shape. Not a bug — it matches the documented design —
but the first usefulness run's protocol masked it (F3 in `bench/usefulness.md`),
which is why `bench/usefulness_stale.py` exists: one server process, edit
mid-session, stale → rebuild → fresh.

### Change

- README freshness section: one short paragraph — the index is refreshed when a
  server process starts; staleness matters within a long-lived session;
  `index_rebuild(path=...)` refreshes a file mid-session without a restart.
- No code change. `bench/usefulness_stale.py` (committed) is the reference
  harness; `bench/usefulness.md` already records the protocol note.

### Acceptance criteria

- README states the session-scoped refresh behavior; tests and behavior
  unchanged.

### Execution note (2026-12-06, shipped)

Shipped as specified, documentation only: one paragraph in the README's MCP
freshness passage (right after the stale-marker paragraph) — refreshes are
session-scoped, edits made while the server is down are picked up at process
start, staleness arises only inside a long-lived session, and
`index_rebuild(path=...)` is the in-session refresh. No code change;
`bench/usefulness_stale.py` stays the reference harness. The CHANGELOG notes
for this step ride with P3.4, per the implementation order. Gates: ruff
clean; 205 unit tests OK; bench gates 16 OK; fallback sim 205 OK (29 skips) —
behavior and tests unchanged.

## P3.4 — exact-key bootstrap (F4, minor)

### Problem

Module-level constants (`SEMANTIC_MEMORY_VEC_STREAM_ROWS = int(os.environ.get(...))`
at `semantic_memory/config.py:71`) are assignments, not symbols, so
`code_search` for a streaming-knob question returns the streaming *functions*
but not the knob's name or location. The working chain — the P2.3 fact supplies
the name, `text_search` pins `config.py:71` — is consistent with the documented
division (exact config keys belong to `text_search`), but the name has to come
from memory first, and nothing points a first-time caller at that chain.

### Change

- Documentation: README/CHANGELOG note the two-step chain for unknown exact
  keys — memory (`recall`/`facts_search`) supplies the name, `text_search`
  pins its location — and that `code_search` covers symbols, not assignments.
- Optional micro-improvement (same phase, last): when a `code_search` query
  contains an ALL_CAPS identifier token (regex `[A-Z][A-Z0-9_]{3,}`) that
  appears in none of the returned hits' text or paths, append one bounded line:
  `exact keys/identifiers live outside the symbol index — use text_search`.
  It fires only when the evidence for the queried key is absent from the hits,
  and is silent otherwise (no ALL_CAPS token, or some hit contains it). The
  existing empty-result messages (`semantic_memory/mcp_server.py:577-587`) are
  untouched.

### Rejected

Indexing module-level assignments as symbols: parser churn, ranking noise from
every module's constants, and against the narrow-index principle (P1.1).

### Acceptance criteria

- With the hint: a T3-style first call (`code_search` "env var controls
  streaming row chunk size for vector scans") that returns hits containing no
  ALL_CAPS token carries the `text_search` pointer.
- Queries without ALL_CAPS tokens, and queries whose hits do contain the token,
  are byte-for-byte unchanged. Unit test pins both directions.

### Execution note (2026-12-06, shipped)

Shipped as specified. `_exact_key_hint` (next to the handler in
`mcp_server.py`) extracts ALL_CAPS tokens from the query with
`[A-Z][A-Z0-9_]{3,}`; when the query carries at least one and no hit's
caller-visible text (qual, sig, doc, path — the fields `code_search` returns,
matched case-sensitively because an exact key is case-exact) contains any of
them, one bounded line is appended:
`exact keys/identifiers live outside the symbol index — use text_search`. The
JSON view carries the same pointer as a `hint` key, so the two views cannot
drift. The empty-result path returns before the hint and keeps its existing
message untouched. The README gains the two-step-chain paragraph (the symbol
index covers symbols, not assignments; memory → name, `text_search` →
location), and the CHANGELOG notes for P3.1–P3.4 ride with this commit, per
the implementation order.

One acceptance-criterion clarification worth recording: criterion 1's quoted
T3 query ("env var controls streaming row chunk size for vector scans")
carries no ALL_CAPS token, so under the mechanical firing rule it cannot
fire — and criterion 2 requires exactly such queries to be unchanged. Read
together they are scenario + contract: the hint serves the T3 chain, and the
call that actually fires is the chain's second step — a `code_search` carrying
the key name memory supplied (`SEMANTIC_MEMORY_VEC_STREAM_ROWS`), whose hits
are the related functions and none of which carries the key. The Change
section's mechanical rule and criterion 2's byte-for-byte silence are the
contract; the tests pin all four directions: fires (text ends with the line,
JSON carries `hint`), silent when a hit's doc carries the token, silent
without a token (data shape pinned exactly), and the empty path unchanged.

Verified live on this repo — the T3 chain's second step: `code_search
"SEMANTIC_MEMORY_VEC_STREAM_ROWS"` returns the streaming functions and ends
with the pointer, JSON `hint` included. One pre-existing quirk observed and
left alone (out of scope): the `useEmbed=false` ranking path (`_fts_count`)
matches tokens case-sensitively against lowercased text, so an ALL_CAPS probe
comes back empty there and the hint never fires — the empty-path message
(which the spec keeps untouched) already guides the caller, and the BM25 path
used by default and by `fast` is case-insensitive.

Gates: ruff clean; 209 unit tests OK (+4); bench gates 16 OK; fallback sim
209 OK (29 skips) — the fixture hits arrive via FTS alone, so both embedding
modes exercise the same paths.

## Implementation order

1. **P3.1** — stopword filtering + collision rule + tests → gates.
   **(Done — shipped as stopword filtering only; the collision rule was
   implemented, measured and dropped. See the execution note.)**
2. **P3.2** — `_file_link` filesystem fallback + docstring/comment updates +
   tests → gates.
   **(Done — shipped as specified; see the execution note.)**
3. **P3.3 + P3.4** — README/CHANGELOG notes; the optional `code_search` hint
   with its tests → gates.
   **(Done — P3.3 README paragraph and the P3.4 hint shipped; the CHANGELOG
   notes for P3.1–P3.4 ride with the P3.4 commit. See the execution notes.)**
4. **Final verification** — full gate sweep (below), usefulness bench re-run
   (T10 must flip to PASS; T4 via `bench/usefulness_stale.py`; T1/T2/T3/T8/T9
   evidence must be preserved), append a new run-log entry to
   `bench/usefulness.md`, add the local decision-stream note to
   `memory/semantic-memory.md`, commit locally (no push).
   **(Done — 10/10 PASS: T10's flip holds, all three hard gates pass, T8
   shows the P3.2 link live, T9 needs its full budget (F5, unchanged);
   run-log entry appended under "Final verification re-run (P3 complete)".)**

## Non-goals

Carried over: do not replace `grep`; do not index binary files; do not search
all files as symbols; do not make `code_search` return full bodies by default;
do not default MCP answers to JSON.

New for P3:

- No bm25 threshold calibration and no corpus statistics.
- No ANN / sqlite-vec work (P2.3 deferrals stay accepted).
- No full-filesystem index; links resolve by existence check, not by indexing.
- No new env knobs for these fixes (stopword list is a code constant).
- No legacy compatibility shims or behavior flags for the changed ranking.

## Gates and verification

```bash
.venv/bin/ruff check .
.venv/bin/python -m unittest discover -s tests -p "test_*.py"
.venv/bin/python -m unittest bench.test_quality bench.test_greptasks
# no-embeddings fallback sim (per bench/usefulness.md repro steps)
.venv/bin/python bench/usefulness_stale.py          # T4 driver, must print PASS
```

Then the usefulness bench re-run per `bench/usefulness.md` "Reproducing":
T10 must PASS (the hard gate), T1/T9 hard gates must keep passing, and the
comparative recall-first-vs-naive numbers must not regress. The run log entry
appended to `bench/usefulness.md` records verdicts, call counts and any
transcript diffs against the 2026-12-06 baseline.