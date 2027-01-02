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

## P8 — Markdown section index (planned 2026-12-30, implemented 2026-12-30)

### Purpose and provenance

Origin: tg-cli development. The decision registry there (`PROPOSALS.md`:
885 KB, 283 ATX headings, ~10.8k lines) is invisible to the symbol index —
`.md` is not in `CODE_EXT` (`codeindex._eligible_file`, codeindex.py:26-34),
and even with the extension registered the 220 KB `MAX_FILE_BYTES` gate
(config.py:105) skips the file. `text_search` covers it lexically only
(literal/regex, no ranking, no vectors, no section structure); the `memory/`
facts layer would duplicate decisions as bullets with a parallel maintenance
cost. P8 brings markdown documents into the symbol index as **sections**:
one heading = one symbol, so `code_search`/`file_outline`/`project_map`
cover decisions and docs with the same hybrid machinery (FTS + vectors,
dedupe, scoping, staleness) as code.

Scale fact for the design: PROPOSALS.md at a 2 MB markdown cap yields ~283
section symbols — embed_text is ≤900 chars each, so the first index pays a
bounded one-off embedding pass (~283 Qwen3 calls); sha256 incremental
rebuilds re-embed only changed files.

### Design decisions (locked)

1. **Headings → symbols, ATX only, fence-aware.** `#{1,6} ` lines outside
   fenced code blocks (``` / ~~~ fence state tracked line by line) become
   symbols; a heading inside a fence is content. Setext headings (`===` /
   `---` underlines) and YAML frontmatter are out (decision: rare in these
   repos, and `---` is ambiguous between setext, frontmatter and thematic
   break). Kind = `"section"`.
2. **Symbol shape.** `name`/`qual` = heading text with markdown decoration
   stripped (backticks, emphasis, link text kept); `start`/`end` = heading
   line to the line before the next heading of the same or higher level
   (EOF when none); `sig` = the heading line verbatim; `doc` = ""; `body` =
   section content capped at `MAX_BODY_CHARS` (extent itself is the true
   heading range — body truncation mirrors the python parser, codeparse.py
   `make`). No dotted qual path: dotted quals feed `_FACT_QUAL_RE` decision
   links and the `Class.method` convention (search.py:72); a markdown
   heading is not a code qual. Dedupe note: two same-text headings in
   different files collapse like same-named functions — acceptable, the
   `file` column keeps hits distinct.
3. **Language registration and dispatch.** `CODE_EXT` gains `".md":
   "markdown"`; `codeparse.parse` dispatches `lang == "markdown"` to a new
   `_parse_markdown(fp)` (in codeparse.py, beside `_parse_python` /
   `_parse_generic` — pure line-based, no tree-sitter). `calls`/`refs` stay
   empty: markdown has no call graph, so `callers`/`callees`/`references`
   are untouched by construction.
4. **Per-language size cap.** `MAX_FILE_BYTES` (220 KB) stays the code cap;
   markdown gets `MD_MAX_FILE_BYTES = 2_000_000` (env
   `SEMANTIC_MEMORY_MD_MAX_FILE_BYTES`), consulted by `_eligible_file` via
   the extension. Rationale: a decision registry is legitimately large
   prose; >220 KB *code* is generated/minified junk and stays capped. The
   walk gate (codeindex.py:32) becomes limit-by-extension, not one constant.
5. **`memory/` stays in `SKIP_DIRS`.** The facts layer owns `memory/*.md`
   (bullets, supersession/archive lifecycle, rebuild on connect); indexing
   the same files as sections would create two search surfaces for one
   text. The markdown cap does not reopen this gate.
6. **Search semantics.** `sym_fts` stays exact-token `unicode61` (no
   stemming — a P7 trade-off that must not flip for markdown): exact tokens
   match ("п192", "REPL", identifiers quoted in prose). Meaning rides the
   vector branch (Qwen3 is multilingual: a Russian question against Russian
   sections). The coverage fill-test rule (shipped this cycle) is the
   prerequisite that makes this work: prose md queries produce scattered
   single-token matches that no longer suppress the vectors.
7. **Tool surface unchanged** (standing non-goal: 20 tools).
   `code_search`, `file_outline`, `project_map`, `review_brief` inherit md
   sections automatically. Test-path penalty applies to md under
   `TEST_PATH_GLOBS` (bench/*.md sinks by default); no new penalty for
   docs — narrowing with `path`/`glob` is the documented precedent
   (README "Why not just grep": test/benchmark crowding).
8. **Freshness.** sha256 per file like every indexed file: an md edit
   re-indexes and re-embeds only that file; `index_rebuild(path=...)` and
   the stale markers work unchanged. `index_stats`/`cli stats` grow a
   `markdown` language line and section counts inside vector coverage.

### Considered and rejected

- **`SEMANTIC_MEMORY_INDEX_EXT=.md=markdown` env hack alone.** Rejected:
  the generic parser finds no `DEF_PATTERNS` for the language and falls to
  `_refs_only` (codeparse.py:381-385) — zero symbols; and the 220 KB gate
  still skips the registry file. Even with patterns, brace-extent
  heuristics do not model heading hierarchy.
- **Chunking oversized files into virtual files.** Rejected: file hashes,
  summaries and staleness are per real file; a per-language cap reaches the
  same result with no architecture change.
- **Dotted heading-path quals** (`Design decisions.1`). Rejected: dotted
  quals are decision-link and Class.method real estate (decision 2);
  heading text keeps tokens and links honest.
- **Porter stemming for `sym_fts`** to cover Russian morphology. Rejected:
  a schema-wide tokenizer change re-ranks code search (the exact P7
  trade-off); vectors carry meaning for prose.
- **Feeding md sections into the fact table.** Rejected: facts are
  human-written decision bullets with supersession/archive; md sections
  are document content with per-file freshness. Two surfaces, no mixing.
- **`.rst`/`.txt`/`.adoc` in the same phase.** Rejected for scope: the
  mechanism (CODE_EXT entry + dispatch + cap) generalizes, but each
  language wants its own structure rules; markdown is the real need.

### Acceptance criteria

1. `_parse_markdown`: every ATX heading level becomes a section symbol with
   the heading-to-next-same-or-higher-heading extent; fenced headings are
   content; decoration is stripped from name/qual; body caps at
   MAX_BODY_CHARS; calls/refs empty. Unit tests cover nesting, fences
   (``` and ~~~), EOF extent, empty sections, CRLF.
2. `.md` files pass `_eligible_file` up to `MD_MAX_FILE_BYTES` (fixture
   >220 KB proves the cap; env override proven); code extensions keep
   220 KB.
3. `memory/` remains skipped; `SKIP_DIRS` unchanged.
4. Search: exact heading/body tokens hit sections (`via=fts`); a prose
   query whose tokens scatter across sections reaches the vector branch
   (stubbed `_vec`, ProseFillTest pattern); `file_outline`/`project_map`
   list sections; `callers`/`callees` unaffected.
5. All new tests fail before the change and pass after; `ruff check` clean;
   the existing unit suite and bench gates stay green unchanged (bench
   fixtures contain no md — gates are not touched).
6. Records: README index-coverage section (md indexed, exact-token FTS +
   vector meaning, cap), CHANGELOG bullet, `memory/semantic-memory.md`
   decision bullet.

### Non-goals (deferred)

- Setext headings, frontmatter, reference links, table structure.
- Russian morphology in `sym_fts` (stemming is a schema-wide phase).
- Section-level drift alerts (path-level P5 covers md files as paths).
- `.rst`/`.txt`/`.adoc` — the cap+dispatch mechanism generalizes; each
  language is its own phase on a real need.
- Heading-anchor links (`#slug`) resolution between documents.

### Implementation order

1. `codeparse.py`: `_parse_markdown` + dispatch + `CODE_EXT` entry
   (tests first: `tests/test_markdown_index.py`, parser section).
2. `config.py`: `MD_MAX_FILE_BYTES` (+env); `codeindex._eligible_file`
   limit by extension (index tests).
3. Search-level tests (stubbed `_vec`, coverage interplay).
4. Records: README, CHANGELOG, memory bullet; PLAN.md status line.

### Gates and verification

- `python -m unittest discover -s tests -p "test_*.py"` — green including
  the new file; `ruff check .` clean; `python -m pytest
  bench/test_quality.py` unchanged.
- Manual E2E on tg-cli: `cli index --root D:\Code\probe\tg-cli` → stats
  show the markdown language and ~283 sections; exact query "п192" hits
  the registry section; a Russian prose query reaches vectors and ranks a
  relevant section in top-k; `callers` on a code symbol unchanged.

## P9 — Streaming index writes: chunked embedding + per-chunk commit (planned 2026-12-30, implemented 2026-12-30)

### Purpose and provenance

Origin: the Qwen3-Embedding-0.6B switch (this cycle). A first full index of
tg-cli (2980 symbols, CPU) ran ~1.5 h with zero observable progress:
`index_paths` embeds **all** changed files in one `embed.embed` call
(codeindex.py:243-245) and writes with a single `con.commit()` at the end
(codeindex.py:307), so the WAL stays empty until the very last minute and an
interrupted run loses everything — no partial state is ever durable. The
owner asked for writes to reach the database during indexing; observability
and resumability fall out of the same change.

### Design decisions (locked)

1. **Chunk the embed+write loop, keep the parse loop as is.** Parsing stays
   a single pass (it is fast, pure CPU); the expensive part — embedding —
   moves from one whole-index batch to chunks of ~128 texts
   (`EMBED_CHUNK = 128`): per chunk, `embed.embed(chunk)` → INSERT the
   chunk's sym/sym_fts/sym_vec rows → `con.commit()`. Per-file chunking is
   too small (tg-cli averages ~17 symbols/file — fastembed batching pays
   off at larger batches); 128 keeps per-chunk overhead low while bounding
   the lost work on interrupt to one chunk.
2. **Vector-position contract moves to chunk scope.** Today a short batch
   drops the whole run's vectors (codeindex.py:246-249). Per chunk, a length
   mismatch drops only that chunk's vectors (symbols still get rows,
   `symbols_without_vectors` + the index_root re-embed pass, codeindex.py:
   378-381, recover them later — the existing machinery already covers
   this).
3. **Parser-generation stamp and vecgen bump commit only on full
   completion.** `mark_gen`/`_mark_parser_gen` and `db.bump_vecgen` stay
   after the last chunk's commit but inside the same transaction boundary
   rule: if the run is interrupted, a resumed run must not see an advanced
   parser_gen for files it never parsed. Unindexed files have no `file`
   row, so the hash check (codeindex.py:225-233) re-parses them regardless
   of the stamp — the stamp only guards already-committed files, which is
   exactly the invariant to preserve.
4. **Interrupted runs become resumable — the real payoff.** Committed
   chunks leave `file` rows with their hashes; the next `index`/
   `index_rebuild` skips them via the existing unchanged-file path. A
   killed 1.5 h run loses at most one chunk instead of everything. This
   needs no new state: it is a property of per-chunk commits.
5. **Progress line to stderr**, one per chunk: `indexed %d/%d files` (or
   symbols), emitted only when stderr is not the CLI's JSON channel — the
   `cli index` command gains a human progress line; the MCP server path
   stays silent (tool results are JSON). Cheap and honest: chunk counts
   are known before the loop from the parsed list.
6. **Partial index is an accepted state.** A query during a running index
   sees whatever chunks are committed — allowed: the index is disposable
   (README), `index_stats` reports real counts, and `symbols_without_
   vectors`/staleness markers already describe partial coverage. Documented
   in the README indexing section, no locking added.

### Considered and rejected

- **Commit per file (no chunking).** Gives WAL growth but keeps one giant
  `embed.embed` call — progress still invisible for the whole embedding
  phase, which is where the time goes. Rejected: does not fix the stated
  problem.
- **Background-embedding with a queue.** Rejected: concurrency inside a
  single-process CLI buys nothing on one CPU-bound model and adds ordering
  complexity (vectors attach by position).
- **A progress callback/observer API for embedders.** Rejected: no consumer
  needs it beyond the CLI line; a print in the loop is the whole feature.
- **WAL checkpointing per chunk to keep the main .db growing visibly.**
  Rejected: `db-wal` growth is already the observable signal; CHECKPOINT
  mid-run would fight SQLite's own checkpointing.

### Acceptance criteria

1. `index_paths` on a corpus with >128 embeddable symbols issues multiple
   `embed.embed` calls and multiple commits; a stubbed `embed.embed` that
   counts calls and raises after N chunks proves (a) chunking, (b) chunks
   before the failure are committed (file rows visible after the exception
   is caught), (c) parser_gen is not advanced.
2. Resume test: index a corpus, kill mid-run via the stub, re-run —
   committed files are skipped (hash hit), remaining files indexed, final
   counts equal a clean full run.
3. Short-chunk vector drop is chunk-local: one bad chunk yields rows
   without vectors while other chunks keep theirs; the index_root
   re-embed pass (existing) recovers them.
4. `cli index` prints the progress line to stderr; MCP server output stays
   pure JSON (existing smoke covers).
5. Embedding wall-time regression on the bench corpus ≤ +20% vs the
   single-batch path (chunk overhead bound; measure, record in the
   implementation commit).
6. Records: README indexing section (partial state + progress line),
   CHANGELOG bullet, `memory/semantic-memory.md` decision bullet.

### Non-goals (deferred)

- Index locking / read-during-write isolation (accepted partial state).
- Parallel embedding across processes/threads (one model, one CPU budget).
- Progress percentages during parsing (parsing is not the slow phase).

### Implementation order

1. Tests first: `tests/test_index_streaming.py` (chunk calls, partial
   commit, resume, chunk-local vector drop) against stubbed `embed.embed`.
2. `codeindex.py`: chunk loop in `index_paths` (+ the index_root re-embed
   pass inherits it automatically); progress line behind a `progress`
   callable parameter (None = silent) so tests stay quiet.
3. `cli.py`: wire the progress callable to stderr.
4. Bench timing note; records (README, CHANGELOG, memory bullet).

### Gates and verification

- `python -m unittest discover -s tests -p "test_*.py"` green including
  the new file; `ruff check` clean; `pytest bench/test_quality.py` gates
  unchanged (bench indexes small fixtures — chunking must not perturb
  results: same vectors, same ranking).
- Manual E2E: re-index tg-cli; WAL grows during the run; `Ctrl+C` mid-run
  then re-run resumes (committed files skipped, wall time on the second
  run proportional to the remainder only).

## P10 — GPU auto-detect for embeddings (planned 2026-12-30, implemented 2026-12-30)

### Purpose and provenance

Origin: the Qwen3-Embedding-0.6B switch (this cycle) made CPU embedding
expensive enough to matter — a first full index of tg-cli (2980 symbols)
ran ~1.5 h, and warm query latency (~0.68 s) exceeds the bench p95 gate
(0.20 s) on CPU alone. The owner's machine has a discrete GPU (RTX 5070
Ti, 16 GB VRAM, driver 621.47 ≥ 580); the standing question: indexing and
embedding should run on the GPU when one is present, CPU otherwise.
Good news from the dependency audit: fastembed 0.10 already does the
detection — `TextEmbedding.__init__` defaults to `cuda=Device.AUTO` and
`common/onnx_model.py:290` selects `CUDAExecutionProvider` whenever
`"CUDAExecutionProvider" in ort.get_available_providers()`;
`preload_pip_cuda_libraries()` (onnx_model.py:53) loads CUDA/cuDNN from
pip `nvidia-*` wheels with no system install; a failed CUDA session falls
back to CPU with a warning (`cuda_fallback_message`). So this phase is
about packaging, an explicit override, and observability — not about
teaching fastembed to see the GPU.

### Design decisions (locked)

1. **Auto is the default; no new detection code.** `embed.model()` keeps
   constructing `TextEmbedding(model_name=config.MODEL_NAME)` with fastembed's
   `cuda=Device.AUTO` default: GPU present → CUDA EP, absent → CPU EP, no
   branching in our code. A GPU-less machine sees zero behaviour change —
   the acceptance bar for this phase.
2. **Explicit override env `SEMANTIC_MEMORY_EMBED_DEVICE`** (`auto` |
   `cpu` | `cuda`, default `auto`). `auto` → pass nothing (fastembed
   default); `cpu` → `providers=["CPUExecutionProvider"]`; `cuda` →
   `cuda=True` (raises if the EP is unavailable — an explicit request must
   not silently degrade). `cuda` and `providers` are mutually exclusive in
   fastembed (onnx_model.py:279-286); the mapping respects that.
3. **Packaging is a documented manual step, not a pyproject extra.**
   `onnxruntime-gpu` and `onnxruntime` install the same `onnxruntime`
   module and fastembed declares the CPU package — an extra cannot
   resolve the conflict cleanly. README documents:
   `pip uninstall onnxruntime` → `pip install "onnxruntime-gpu[cuda,cudnn]"`
   (CUDA 13 build; ORT ≥1.27 ships it, driver 580+ required). The venv
   install order matters and lives in docs, not automation.
4. **Factual provider reporting.** New `embed.provider()` reads
   `_model.model.get_providers()[0]` after first use; `index_stats` and
   `cli stats` grow an `embed_provider` field (`cuda` / `cpu` /
   `unavailable`). The question "did this index run on the GPU?" gets an
   answer without reading CPU counters. `embed.provider()` never loads the
   model (None before first use).
5. **Mixed-device vector tolerance is a documented property, not a bug.**
   GPU-fp32 and CPU-fp32 embeddings differ in op order: same model, same
   space, cosine ≥ 0.99 for identical text (measured, recorded as a gate
   below). The model stamp (`meta.embedding_model`) does not change with
   the device — no index reset on device switch, and vectors computed on
   either device coexist in one table legitimately.
6. **The `threads` parameter stays CPU-only.** On the CUDA path fastembed's
   `threads` controls CPU EP threads for fallback ops; leave the current
   default (do not zero it) — a silent zero would cripple the fallback.

### Considered and rejected

- **Own GPU probing (nvidia-smi / pynvml / torch.cuda) in embed.py.**
  Rejected: fastembed's AUTO already keys on `ort.get_available_providers()`,
  which is the exact capability that decides; a second detector can only
  disagree with the one that matters.
- **A `cuda = ["onnxruntime-gpu[cuda,cudnn]"]` pyproject extra.**
  Rejected: installing it alongside the CPU package that fastembed pulls in
  corrupts the `onnxruntime` module (same files, two distributions); the
  manual uninstall/install step in README is honest about the conflict.
- **Hard-fail when `SEMANTIC_MEMORY_EMBED_DEVICE=cuda` but the EP is
  missing.** Kept as a raise (decision 2): the opposite (silent CPU
  fallback on an explicit request) recreates the 1.5 h mystery this phase
  documents against. `auto` keeps fastembed's soft fallback + warning.
- **Device in the model stamp / separate index per device.** Rejected:
  vectors are device-independent up to fp rounding (decision 5); splitting
  indexes would double disk and rebuild cost for noise.
- **FP16 model on GPU.** Rejected for this phase: changes vector values
  enough to matter for the dedupe thresholds (DEDUPE_SIM 0.92); a later
  phase can weigh speed against the threshold calibration.

### Acceptance criteria

1. `SEMANTIC_MEMORY_EMBED_DEVICE=cpu` passes
   `providers=["CPUExecutionProvider"]` to TextEmbedding; `=cuda` passes
   `cuda=True`; `auto`/unset passes neither (stubbed TextEmbedding in unit
   tests asserts the kwargs).
2. `=cuda` on a machine without the CUDA EP raises with a message naming
   the env var and the install command (no silent degradation).
3. `index_stats`/`cli stats` report `embed_provider`; before first embed
   it is null/absent, after an embed it names the actual provider
   (stubbed model returning a fixed provider list).
4. Cosine gate (manual, recorded in the implementation commit): same text
   embedded on CPU and CUDA gives cos ≥ 0.99; wall-time of the tg-cli
   re-index and of a warm query before/after, both numbers in the commit
   message or bench/usefulness.md.
5. No behaviour change on a CPU-only machine: existing suite green
   unchanged (the stubs never see a device kwarg under `auto`).
6. Records: README (GPU section: manual install step, auto-detect, env
   override, provider in stats), CHANGELOG bullet,
   `memory/semantic-memory.md` decision bullet.

### Non-goals (deferred)

- FP16/INT8 GPU inference and its threshold recalibration.
- Multi-GPU (`device_ids`) — single-GPU machines are the target; the env
  covers the single-device case only.
- Automatic onnxruntime-gpu installation (decision 3 — manual step).
- Latency-gate rebalance: if the GPU lands, the p95 gate may pass without
  touching `-Q` quantization or the threshold — measure first, decide
  after (owner decision, this cycle's open question).

### Implementation order

1. Tests first: `tests/test_embed_device.py` (kwargs mapping, explicit-cuda
   raise, provider field in stats).
2. `embed.py`: env parsing + provider plumbing + `embed.provider()`.
3. `codeindex`/`cli`/`mcp_server` stats surfaces: `embed_provider`.
4. Manual E2E on the GPU box: install onnxruntime-gpu per README, re-index
   tg-cli (wall time), warm-query latency, cos cpu/gpu gate, fallback
   check (`SEMANTIC_MEMORY_EMBED_DEVICE=cuda` with onnxruntime CPU-only
   must raise).
5. Records (README, CHANGELOG, memory bullet); latency-gate question
   resolved with the measured numbers.

### Gates and verification

- `python -m unittest discover -s tests -p "test_*.py"` green including
  the new file; `ruff check` clean; `pytest bench/test_quality.py` —
  latency numbers recorded, gate decision escalated to the owner with
  measurements (not silently relaxed).
- Manual E2E above; the CPU-only path is proven by the unchanged suite.

## P11 — Index observability & async rebuild (planned 2026-12-30, implemented 2026-12-30)

### Purpose and provenance

Origin: the same Qwen3 cycle that produced P9/P10. With a ~1.5 h CPU index
and a synchronous `index_rebuild` (mcp_server.py:1183 blocks the MCP call
for the whole run), an agent on the owner's machine — possibly the same
computer as the index run — has no way to see progress, cannot search
without risking a multi-hour tool call, and two writers (MCP server +
CLI) can collide on the write lock (`busy_timeout=5000`, db.py:109).
The owner's questions: how is progress observed, is a new MCP status
tool needed, should searches hard-error "index stale", and the
same-machine case must work. Answers locked below: observe through the
existing surfaces (no new tool — standing non-goal "tool count stays
20"), annotate searches softly (never error), make rebuild async with a
single-runner guard. P9 supplies the substrate: chunked commits make
per-chunk progress durable and cross-process readable (WAL), and its
resume property is what makes an interrupted async run recoverable.
Depends on P9 (chunks + progress base) and P10 (`embed_provider` field).

### Design decisions (locked)

1. **Progress lives in the database: `meta.index_progress`.** The P9
   chunk loop writes `{done_files, total_files, started_at, mode, pid}`
   after each chunk commit and deletes the key on completion. WAL makes
   it readable from any process (MCP server, CLI, ad-hoc script) while a
   run is in flight; the key is the single source of truth, not a
   log. A dead `pid` means the run died: the key is stale, not live.
2. **No new MCP tool — `index_stats` grows three fields**: `indexing`
   (the progress dict while a run is in flight, null when idle),
   `embed_provider` (P10: `cuda`/`cpu`/null before first embed), and
   `indexing_elapsed_s` (now − started_at). The 20-tool ceiling stays
   (Deferred register); a dedicated `index_status` would duplicate
   `index_stats` almost entirely. CLI gains the same fields in
   `cli stats`.
3. **Searches annotate staleness, they never error.** When
   `staleFiles + missingFiles` crosses a threshold (default: > 0 for
   `code_search`/`recall`, mirroring the existing embedded hint style),
   responses carry a compact note — `index: N stale files — consider
   index_rebuild(path=...)` — reusing the wording already embedded at
   mcp_server.py:385 and :506. The model sees the staleness and decides;
   a hard error would block every search during the index window and
   turn maintenance into a retry storm. The index is disposable and
   partial by design (P9 decision 6): stale results beat no results.
4. **`index_rebuild` becomes async with a single-runner guard.** It
   spawns a background thread running the existing `index_paths` path,
   returns immediately (`{"started": true, "files": N, "symbols": M}`),
   and refuses a second concurrent run: if `meta.index_progress` exists
   with a live pid, the call returns `{"indexing": <progress>,
   "message": "already indexing"}` instead of starting a duplicate.
   A stale key (dead pid) is cleared and treated as an interrupted run —
   P9 resume semantics apply (committed files skipped by hash).
5. **Same-machine coordination is the guard plus short locks.** Two
   writers (MCP server thread + a CLI run on one machine) serialize
   through SQLite; P9's per-chunk commits keep each write-lock hold to
   one chunk, so `facts_add` and friends no longer wait behind a
   whole-index transaction. The guard in decision 4 prevents the worse
   case — two full runs doubling work and thrashing the lock.
6. **Thread lifecycle inside the server process.** One daemon thread,
   started lazily by `index_rebuild`; exceptions in the thread clear
   `index_progress` and record `meta.index_error` (message + time),
   surfaced by `index_stats` — a failed background run must not leave a
   zombie progress key or a silent failure. Process-exit mid-run relies
   on the pid check (decision 1), not on thread cleanup.

### Considered and rejected

- **A dedicated `index_status` MCP tool.** Rejected: duplicates
  `index_stats`, breaks the 20-tool non-goal for three fields' worth of
  delta.
- **Hard "index stale" error from search tools.** Rejected (decision 3):
  blocks useful work during the index window; the soft note carries the
  same information and leaves the decision to the model.
- **Synchronous `index_rebuild` with a longer client timeout.**
  Rejected: hours-long tool calls are hostile to any MCP client; async
  + progress is the honest shape for a background job.
- **Advisory file lock / dedicated lock table for the runner guard.**
  Rejected: `meta.index_progress` with pid liveness is the same
  information in a place every surface already reads; a second
  mechanism can disagree with it.
- **Lowering the indexing thread's CPU priority / throttling.**
  Deferred: GPU (P10) removes most CPU contention; measure first —
  thread priority is platform-specific folklore and a later phase if
  real contention shows.
- **Search-tool auto-trigger of rebuild on staleness.** Rejected:
  silent maintenance during a read is surprising and unbounded; the
  note + explicit `index_rebuild` keeps agency with the caller.

### Acceptance criteria

1. Progress key: with a stubbed `embed.embed`, indexing a corpus of >1
   chunk shows `meta.index_progress` mid-run (counts advance) and the
   key is gone after completion (stub raises mid-run: key persists with
   the dead-run pid, `index_error` path covered by decision 6).
2. `index_stats` renders `indexing` while a run is in flight (stubbed
   thread + second connection reading the key), `embed_provider` after
   an embed, and both are null/absent when idle. Tool list stays 20
   (existing surface test extended).
3. Staleness note: corpus with stale files → `code_search`/`recall`
   responses carry the note and still return results; clean corpus → no
   note; no search path raises on staleness.
4. Async guard: `index_rebuild` returns `started` immediately; a second
   call while the stub thread runs returns `already indexing` with
   progress; after completion the key clears; a killed run (dead pid in
   key) is cleared and the next call resumes via P9 hash-skip — final
   counts equal a clean run.
5. Two-writer smoke: a chunked index run in one connection plus
   `facts_add` writes in another never surfaces "database is locked"
   under the default `busy_timeout` (chunk-lock bound; if the bench
   corpus is too small to prove it, the gate is documented manual).
6. Records: README (observability: progress key, stats fields, async
   rebuild, soft notes), CHANGELOG bullet, `memory/semantic-memory.md`
   decision bullet.

### Non-goals (deferred)

- Thread priority / CPU throttling of the index worker (measure first).
- Progress during parsing (parsing is not the slow phase; P9 scope).
- Cancellation API ("stop indexing") — a killed process plus pid-stale
  detection covers the realistic cases; a cooperative-cancel button is
  its own phase if ever needed.
- Multi-root / multi-index parallelism — one root per process, one run
  at a time (the guard assumes it).

### Implementation order

1. After P9 lands (this phase builds on chunk commits and resume).
2. `codeindex`: progress-key write/delete inside the chunk loop +
   `index_error` handling; tests with stubbed embed.
3. `mcp_server`: async `index_rebuild` + guard; `index_stats` fields;
   staleness notes in `code_search`/`recall` text builders.
4. `cli`: `stats` fields; `cli index` keeps synchronous (human runs it
   in a terminal; the progress line from P9 is the observability).
5. Records (README, CHANGELOG, memory bullet).

### Gates and verification

- `python -m unittest discover -s tests -p "test_*.py"` green including
  new tests; `ruff check` clean; `pytest bench/test_quality.py`
  unchanged (small fixtures: async rebuild of tiny corpora completes
  within the stub, no gate perturbation).
- Manual E2E on tg-cli: start `index_rebuild` (async), poll
  `index_stats` from a second process — progress advances; searches
  during the run return results with the staleness note where due; kill
  mid-run, re-call — resume, final counts equal the clean run;
  `facts_add` during the run succeeds (no lock errors).

## P12 — Light unit tests: stubbed embeddings, features only (planned 2026-12-30, implemented 2026-12-30; owner-approved)

### Purpose and provenance

Origin: the Qwen3-Embedding-0.6B switch made the unit suite model-bound.
Measured composition of the ~22 min full run (282 tests): the suite loads
the 2.3 GB model in-process (~15-40 s, once) and pays CPU embedding
(~0.3-0.7 s per text) in every test that indexes or searches; `tests/
test_cli.py` alone spawns 28 `run_cli` subprocesses and each reloads the
model from scratch. Owner decision 2026-12-30: rewrite the tests — no
heavy calls, no performance testing in the unit suite, feature coverage
only. Quality/latency gates stay where they already are
(`bench/test_quality.py`, real model, run separately). Expected result:
~2-4 min suite, zero model loads.

### Design decisions (locked)

1. **Deterministic fake vectors live in the package, not only in tests**:
   new `semantic_memory/fakevec.py` — bag-of-words hashing into 64 dims
   (each content token contributes to a few dims derived from
   `hashlib.sha256(token)`, L2-normalised). Hashing via `hashlib`, never
   `hash()`: Python string hashing is salted per process, so `hash()`
   would break cross-process determinism (CLI subprocesses must produce
   the same vectors as the in-process suite). Properties the tests rely
   on: identical text → cos 1.0; shared token → positive cos controllable
   by overlap; disjoint texts → cos ≈ 0 (below MIN_VECTOR_SIM).
2. **Env hook `SEMANTIC_MEMORY_EMBED_FAKE=1` in `embed.py`** (owner
   confirmed variant (a)): when set, `embed.embed` returns `fakevec`
   vectors without touching fastembed; `available()` keeps reporting the
   real install state so stats stay consistent. This is the test-support
   hook for subprocess tests; documented as such in the module docstring.
3. **In-process stub for the suite**: `tests/embedstub.py` with
   `use_embed_stub()` (setUpClass installs `embed.embed = fakevec`-backed
   stub, tearDownClass restores — the pattern test_facts_lifecycle and
   test_index_streaming already use). Test modules that need controlled
   cosine (thresholds, fill-test) keep hand-built stub vectors as today;
   fakevec is the default for everything that only needs *some* vectors.
4. **Migration order by weight**: `test_semantic_memory.py` (79 tests,
   drop the `real(texts[0])` calls — they load the model for one text),
   then the ranking modules (`test_search_quality`, `test_subquery_
   coverage`, `test_dedupe`, `test_scoping`) — assertions convert from
   model-dependent quality to stub-controlled ranking facts (same
   branches exercised, deterministic expectations); then audit
   `test_treesitter`/`test_text_search`/`test_calls_refs`/`test_freshness`
   for stray real-embedding paths (parsing/FTS tests are expected to be
   already light).
5. **`test_cli.py` subprocesses set `SEMANTIC_MEMORY_EMBED_FAKE=1`** in
   their env (`run_cli` helper): 28 model reloads → zero; the CLI vector
   branches still execute (fake vectors), so coverage is kept, unlike the
   rejected lexical-only variant.
6. **No timing assertions in the unit suite.** Any `assert ... < t` /
   duration check is removed; latency/perf measurement lives only in
   bench. Feature tests assert behaviour, not speed.
7. **Nothing in the unit suite may import or load fastembed.** Gate:
   the suite runs with the model absent from the cache (prove by
   temporarily pointing SEMANTIC_MEMORY_MODEL at a nonexistent name —
   with the stub installed, the run must not touch it).

### Considered and rejected

- **`hash()`-based vectors.** Rejected: per-process salt (PYTHONHASHSEED)
  breaks determinism across the CLI subprocesses vs the main process.
- **Fake `fastembed` module via PYTHONPATH (variant (b)).** Rejected by
  owner choice: CLI vector branches would go uncovered and the shadow
  module is a hack with import-order fragility.
- **`SEMANTIC_MEMORY_MODEL=<MiniLM>` for the suite.** Rejected: every
  CLI subprocess still loads a 241 MB model, and the suite would test a
  non-default model while shipping the Qwen3 default.
- **Keeping a real-model integration test in the unit suite.** Rejected:
  that is the 22-minute cost; real-model coverage is bench's job
  (`bench/test_quality.py` stays untouched, gates and fixtures as is).
- **Parallelising the suite (pytest-xdist).** Rejected for this phase:
  with stubbed embeddings the suite is fast; parallelism adds ordering
  hazards (cwd/global-state tests) for little gain.

### Acceptance criteria

1. `fakevec` determinism: same texts → identical vectors in two separate
   processes (different PYTHONHASHSEED) and across runs; cosine
   properties hold (identical 1.0; shared-token overlap positive and
   ordered by overlap; disjoint ≈ 0 < MIN_VECTOR_SIM). Unit-tested.
2. Full unit suite green with zero model loads: wall time ≤ 5 min
   (measured, recorded in the commit); the nonexistent-model proof from
   decision 7 passes.
3. `test_cli.py`: `run_cli` sets the env hook; a CLI test exercising a
   vector branch (e.g. `code` with a prose query) succeeds on fake
   vectors — no fastembed import in the subprocess (assert via env or
   stub sentinel).
4. Coverage parity: every feature branch the current suite exercises is
   still exercised (search merge, fill test, dedupe thresholds, facts
   lifecycle, CLI wiring, MCP handlers) — the rewrite converts
   expectations to stub-controlled values, it does not drop tests; test
   count per module may change, coverage of the listed branches may not.
5. `bench/test_quality.py` untouched (real model, gates as they are —
   the latency-gate question stays open and is not this phase's).
6. `ruff check` clean; records: CHANGELOG bullet,
   `memory/semantic-memory.md` decision bullet; README only if the env
   hook deserves a line (test-support — likely a docstring only).

### Non-goals (deferred)

- Touching bench (quality/latency suite stays real-model).
- Production embedding performance (that is P10's GPU).
- Suite parallelisation.
- Removing the env hook later: it stays as documented test support.

### Implementation order

1. `semantic_memory/fakevec.py` + unit tests for determinism/cosine.
2. `embed.py`: env hook (small, documented).
3. `tests/embedstub.py` + convert `test_semantic_memory.py`.
4. Convert ranking modules; audit the light ones.
5. `test_cli.py` env hook; remove any timing assertions.
6. Measure (wall time, record), records (CHANGELOG, memory bullet).

### Gates and verification

- `python -m unittest discover -s tests -p "test_*.py"` green, ≤ 5 min;
  `ruff check` clean; nonexistent-model proof (decision 7) passes.
- `pytest bench/test_quality.py` — run once after the phase to confirm
  the suite rewrite did not change any behaviour bench depends on
  (bench is not gated by this phase's timing).

## P13 — `code_dupes` as the 21st MCP tool (planned 2026-12-30, implemented 2026-12-30; owner-approved)

### Purpose and provenance

The copy-paste detector has existed since `6720698` (`feat(search): add dupes
command`) as an engine function (`search.find_dupes`) and a CLI command
(`semantic_memory.cli dupes`), but it was never exposed over MCP: the `TOOLS`
list and `HANDLERS` table in `mcp_server.py` stayed at 20 entries, and the
string "dupes" never appears in the server's history on any branch. A tg-cli
review (п194/п195, 2026-12-30) that needed duplicate detection had to shell
out to the CLI; an MCP caller had no way to reach it.

Owner decision 2026-12-30: expose `find_dupes` as the 21st MCP tool, lifting
the standing "tool count stays 20" non-goal for this feature. Scope is
exposure only — no baseline, no trend, no `review_brief` integration. Owner's
rationale: the tool returns *candidates*; whether a pair is debt or by-design
is a review-time judgement the tool must not pre-filter, because a pre-filter
risks hiding real debt.

### Design decisions (locked)

1. **No engine change.** `search.find_dupes` (search.py:1055) already returns
   `{pairs, total, skipped, threshold, scope, capped}`; the handler is pure
   presentation over it. The gate (`CODE_DUPE_SIM`), the per-name bound
   (`DUPES_MAX_PER_NAME`), the scope rules and determinism are inherited
   verbatim.
2. **Tool name `code_dupes`** — pairs with the `code_search`/`text_search`
   family and says "code duplication". The CLI keeps its short `dupes`.
3. **Parameter names follow `code_search`**: `scope` (all|source|tests,
   default `source`), `minSim` (→ `min_sim`), `path` (→ `path_filter`,
   validated by `_normalize_args`), `k` (→ `limit`, default 40), `format`
   (`_FORMAT`). The default `scope` is `source` — matching the CLI and
   `find_dupes`, not `code_search`'s `all`; test boilerplate is legitimately
   repetitive, and `scope: "all"` is one flag away for callers who want test
   pairs too.
4. **Handler mirrors `_h_project_map`/`_h_code_search`**: read args, validate
   `scope` in-handler (a bad value is a message, not a raised error, as in
   `code_search`), call `search.find_dupes`, build `data` (the engine result)
   + `text`, return `ToolResult`. `format: "json"` returns `data` via
   `render`, so the two views cannot drift. Text lines mirror the CLI `dupes`
   output (cli.py:394-408); the pair line uses `file:start-end qual [kind]`
   (the CLI prints `file:start`; the extra `end` is strictly more precise and
   the surfaces are independent). The index-level `_index_stale_note` is
   appended to text and `data["indexNote"]`, as in `code_search`.
5. **Two count assertions move 20 → 21**: `test_semantic_memory.py` (the
   tool-list test) and `test_index_observability.py` (`test_tool_count`,
   renamed from `test_tool_count_stays_twenty`). MCP handler tests live in
   `test_dupes.py` (render, json, empty→message, bad scope→message, k
   truncation), reusing the existing dupes fixtures.

### Considered and rejected

- **Baseline (accepted pairs) / trend.** Rejected by owner for this phase:
  exposure only. The tool surfaces candidates; pre-filtering by-design pairs
  risks hiding real debt. A baseline can be a later phase if the noise
  demands it.
- **`review_brief` integration.** Rejected: it would run `find_dupes`
  (pairwise SequenceMatcher) inside every `review_brief` call — a cost the
  exposure-only scope does not justify.
- **Tool name `dupes` (match CLI) or `find_dupes` (match engine).** Rejected
  in favour of `code_dupes`: the MCP surface uses `code_*`/`*_search` family
  names, and `find_*` reads as an engine verb, not a tool noun.
- **Default `scope: "all"` (match `code_search`).** Rejected: dupes' default
  stays `source` like the CLI; `all` is available per-call.

### Acceptance criteria

1. `code_dupes` is dispatchable: `call_tool(con, "code_dupes", {...})` returns
   the pairs the CLI `dupes` prints for the same scope/threshold.
2. `format: "json"` returns the engine result dict (`pairs`, `total`,
   `skipped`, `threshold`, `scope`, `capped`).
3. An index with no matching pair returns the message, not an error; a bad
   `scope` returns a message, not a raised error; `path` is validated (an
   escape from the root is rejected by `_normalize_args`).
4. The two count assertions read 21; the full unit suite is green; `ruff
   check` clean.
5. Records: this P13 section, the Deferred-register note, a CHANGELOG bullet,
   and the README tool list (two places).

### Non-goals (deferred)

- Baseline / accept-expiry / trend (later phase if the noise demands it).
- `review_brief` dupes section.
- Any engine change to `find_dupes` (gate, bound, scope, scoring).
- Per-row freshness markers (the `sym` rows carry none; index-level note only).

### Implementation order

1. `mcp_server.py`: TOOLS entry, `_h_code_dupes` handler, HANDLERS entry.
2. Tests: bump the two counters; add MCP handler tests in `test_dupes.py`.
3. Records: PLAN.md P13, Deferred-register note, CHANGELOG, README.
4. Run the unit suite + `ruff check`.

### Gates and verification

- `python -m pytest tests/` green; `ruff check` clean on the changed files.

## P15 — Ephemeral VRAM window: RAM master at rest, GPU only while indexing (planned 2026-12-31, implemented 2026-12-31; owner-approved)

### Purpose and provenance

P10 (2026-12-30) put embeddings on a discrete GPU automatically:
`SEMANTIC_MEMORY_EMBED_DEVICE=auto` rides `CUDAExecutionProvider` whenever
onnxruntime is GPU-built. Side effect: the resting MCP process became a
permanent VRAM tenant — the Qwen3-0.6B master (~2.2 GB of weights) sits in
VRAM 24/7 on a 16 GB card the owner also uses for other programs. The owner's
requirement (2026-12-31): the model lives in RAM at rest; VRAM serves indexing
only and returns to the driver when the run ends; the next indexing run copies
it back in. Verified goal: the freed VRAM must be allocatable by another
process.

Measurements grounding the design (RTX 5070 Ti + onnxruntime-gpu 1.32,
2026-12-31; MiniLM 224 MB as the lifecycle proxy, Qwen3 extrapolated):

- dispose returns memory: `del` + `gc.collect()` freed the session within
  ~0.5 s (wrapper refs + ORT arena shrinkage); a separate process
  `cudaMalloc`ed the whole freed volume (rc=0). Floor: ~200 MiB idle CUDA
  context until process exit.
- no accumulation: 3 wrapper cycles + 6 raw cycles stayed flat.
- throughput: Qwen3 GPU 146.7 texts/s vs CPU 8.4 (17.5×); CPU query ~50 ms;
  window build ~2.5–4 s for Qwen3 (0.91 s of it is the 2.23 GB cold read
  from the OS file cache).
- CPU master: ~1.8 GB RAM, ~2.5 s build — an acceptable resting tenant.

### Design decisions (locked)

1. Fourth device value `ephemeral` (`auto|cpu|cuda` keep their P10 behavior):
   the at-rest master builds with `providers=["CPUExecutionProvider"]` (RAM);
   the CUDA session is built lazily and exists only inside a window.
2. `embed.vram_window()` — context manager marking the span. Depth is
   per-thread (`threading.local`), so a query served during a background
   rebuild (P11) never rides the indexer's window. The outermost close drops
   the session (`del` + `gc.collect()`) on every exit path, exceptions
   included.
3. The window wraps `codeindex.index_paths`'s chunk loop (the P9 substrate) —
   the only bulk embedder. `index_root`'s vector-repair tail routes through
   `index_paths` and windows the same way when it is large enough.
4. Threshold `config.VRAM_WINDOW_MIN_TEXTS` (default 32, env
   `SEMANTIC_MEMORY_VRAM_MIN_TEXTS`): below it the CPU master beats the
   session build, so tiny incremental re-indexes never touch VRAM. The owner's
   initial guidance was ~256 (conservative against build variance); 32 is the
   measured break-even at the rates above (~27 texts) — the deviation is
   recorded here, and the env knob makes either value a config choice.
5. Degrade is sticky and process-wide: a window whose CUDA EP cannot load —
   or that fastembed silently falls back to CPU (the P10 finding) — sets
   `_gpu_degraded`; every later embed routes to the CPU master,
   `gpu_status()` reports "degraded", and no window ever retries the GPU.
6. Stats surface: `embedMode` (normalized device setting) + `embedGpu`
   (None outside ephemeral; idle|loaded|degraded inside). `embedProvider`
   keeps its P10 meaning — the master's provider. Text surfaces (MCP
   `index_stats`, `cli stats`) append `· gpu: <state>` in ephemeral mode
   only, so other modes render byte-identical.
7. The P12 fake hook (`SEMANTIC_MEMORY_EMBED_FAKE`) short-circuits before any
   model routing — the window lifecycle stays invisible to the unit suite.
8. No TTL on the session: the owner's requirement is "after indexing — gone";
   the immediate drop on close is exact, a TTL would only hold VRAM longer.

### Considered and rejected

- torch backend for the embedding model: replaces the fastembed/ORT stack and
  risks numeric divergence in stored vectors (the P10 device-independence
  invariant covers fp rounding within ORT, not a backend swap).
- One persistent CUDA session + arena shrinkage only: weights stay resident —
  VRAM is occupied at rest, which is exactly what the owner asked to remove.
- Injecting an external `InferenceSession` into fastembed: the library does
  not accept external sessions; the two-session design (CPU master +
  ephemeral CUDA) is the supported shape.
- TTL-based eviction: holds VRAM after the run ends; the requirement is
  immediate return.

### Acceptance criteria

1. ephemeral: at rest no CUDA session exists (`gpu: idle`; the ~200 MiB idle
   context is the floor); during indexing the CUDA session serves the chunk
   loop; after the run the VRAM is returned (measured: separate-process
   `cudaMalloc` of the freed volume succeeds).
2. `auto`/`cpu`/`cuda` behavior is unchanged from P10 — existing stats keys
   keep their values; `embedMode`/`embedGpu` are additive.
3. A run below the threshold never builds a CUDA session.
4. Queries and facts outside a window never ride the GPU session (the
   per-thread depth pins this).
5. An unloadable CUDA EP degrades to the CPU master for the process lifetime
   (`gpu: degraded`), vectors still served.
6. Vectors stay device-independent (P10 invariant): the ephemeral switch does
   not touch the model stamp and does not reset the index.
7. Live acceptance on Qwen3 (nvidia-smi before/during/after a tg-cli window +
   run timings): deferred by owner decision 2026-12-31 — the card had ~0.9 GiB
   free (Qwen3 weights alone are ~2.1 GiB); the mechanism stands proven by the
   E2E probes below. Re-run when ~3 GiB of VRAM is free.

### Non-goals (deferred)

- No adaptive VRAM budgeting — the threshold env knob is the control.
- No GPU for queries/facts (indexing-only by requirement; warm CPU query
  ~50 ms is acceptable).
- No fastembed/onnxruntime version or pin changes.
- P14 (dupes baseline) is a separate task and keeps its number.

### Implementation order

1. `embed.py`: `mode()`, the ephemeral branch of `_device_kwargs()`,
   `_build_gpu_model()`, `vram_window()`, `_active()`, `gpu_status()`.
2. `config.py`: `VRAM_WINDOW_MIN_TEXTS`.
3. `codeindex.py`: `_embed_window()` + the chunk-loop wrap in `index_paths`.
4. `search.py`: stats `embedMode`/`embedGpu`; `mcp_server.py` + `cli.py`
   text `· gpu:` suffix.
5. `tests/test_embed_ephemeral.py` (16 cases); docs: README, this plan,
   CHANGELOG, memory bullet.

### Gates and verification

- pytest: 363 passed (347 + 16 new); ruff clean.
- Unit-pinned: window lifecycle (build/drop/rebuild/nesting/exception),
  threshold gating both sides, sticky degrade (both failure shapes),
  fake-hook bypass, mode normalization, stats keys, codeindex integration
  (over/under threshold).
- E2E probes 2026-12-31 (real stack, tg-cli root, throwaway DBs):
  - below threshold (1 text < 32): the run stayed on the Qwen3 CPU master
    (build 2.7 s), VRAM flat for the whole phase — criterion 3 proven.
  - forced window under VRAM starvation (~0.9 GiB free): the session built
    (+~0.5 GiB sampled), served the embed, the outermost close dropped it
    and usage returned to baseline; the run completed (coverage 1/1). ORT
    scattered nodes to CPU itself, so the sticky degrade did not fire —
    providers[0] stayed CUDA; the run survived anyway.
  - MiniLM lifecycle on the exception path: session built (+360 MiB), the
    first Run died mid-inference (Attention node needs cuDNN, absent in the
    venv), the window still dropped the session and returned VRAM.

### Execution notes

- 2026-12-31, owner decision: accept the evidence above and defer the full
  Qwen3 window acceptance (a healthy window needs ~3 GiB free; the card had
  ~0.9 GiB). Re-run when VRAM frees: nvidia-smi before/during/after on
  tg-cli + full-vs-small run timings.
- Follow-up candidates, not approved: (1) embed() does not guard m.embed —
  a mid-run ORT failure kills the whole indexing run (CLI traceback; the
  MCP P11 worker records index_error); pre-P15 shape, options: catch →
  None + warning, or degrade. (2) MiniLM needs cuDNN on GPU (venv carries
  the [cuda] extra only); production Qwen3 does not — no action unless
  MiniLM GPU is wanted. (3) gpu_status "loaded" means the EP initialized;
  actual device residency depends on free VRAM (ORT node scattering).
- 2026-12-31: owner approved — SEMANTIC_MEMORY_EMBED_DEVICE=ephemeral added
  to the MCP config (opencode.jsonc semantic-memory block, environment key);
  the owner restarts MCP and tests. Basalt probe recorded: the local LLM
  server (opencode provider "local", 127.0.0.1:47831/v1, api_key false)
  serves /v1/chat/completions, /v1/completions, /v1/responses and
  /v1/messages only — /v1/embeddings is not implemented, so the
  OpenAI-compatible embeddings backend (P16 candidate) stays deferred.
  Owner decision 2026-12-31: basalt will not gain /v1/embeddings in the
  foreseeable future — P16 is closed as rejected, not merely deferred;
  revisit only if a different local embeddings source appears.

## BUG — Zero-symbol files: outline misreport + code-search blind spot (found 2026-12-31 — fix pending owner decision)

### Purpose and provenance

Found 2026-12-31 while mapping tg-cli's data flows: `outline tg_cli/agentd_ops.py`
and `outline tg_cli/harness.py` answered "file not indexed" although both files
exist and are in the index, and `code --fast` never surfaced their docstrings
(literal queries for docstring text missed both files). Both are pure re-export
facades (imports + `__all__`, zero definitions); `tg_cli/harness_prompts.py`
(291 lines of prompt constants) is symbol-less the same way.

### Diagnosis (verified against the tg-cli index DB)

The index DB (`31f6546fe2d21d4a.db`, root tg-cli, 183 files, indexed
2026-12-31) says:

- `file` rows DO exist for both facades (summary "python: no symbols",
  imports, line counts) — the P9 zero-symbol flush (`e929af0`) works; the
  index is fresh. The initial "the indexer skips these files" reading was
  wrong; the defect is narrower and sharper.
- **Defect A — false "not indexed".** `outline` (cli.py:329-334) and
  `file_outline` (mcp_server.py:859-866) query `sym WHERE file = ?` first and
  report "not indexed" on zero rows. A symbol-less file IS indexed; the tool
  lies, and the lie sends the caller to raw-read the file and distrust the
  index (exactly what happened in the tg-cli session: two verification detours).
- **Defect B — symbol-less content is unsearchable.** `_write_parsed_file`
  (codeindex.py:341-395) writes sym/sym_fts/sym_vec rows per symbol only and
  `search_symbols` (search.py:699, sym_fts at :781) reads sym_fts/sym_vec only,
  so a file without definitions has no searchable text at all: facades and
  constants-only modules are black holes for `code` (FTS + vector). The same
  root causes a wider gap: the Python parser emits only FunctionDef/ClassDef
  symbols (`_parse_python`), so the module docstring + preamble of EVERY file
  never reaches sym_fts/sym_vec — only `text_search` (live walk) can reach
  them, and the `code` miss hint ("use rg --hidden") does not say so.
- **Minor C — polish.** `summarize()` (codeindex.py:301-327) takes the
  `-*- coding: utf-8 -*-` line as the summary head (visible in harness.py's
  file row); `stats` has no "files without symbols" counter, so the blind
  spot is invisible at a glance.

### Fix options

Every option ships the Defect A fix first (independent, small): check `file`
before `sym` — no row → "not indexed" + reason (extension/size/coverage glob
or new file, suggest index); row without symbols → "indexed, no symbols
(N lines)" + summary/imports, exit 0.

- **(a) Preamble pseudo-symbol (recommended).** One synthesized symbol per
  file, kind="module", name/qual = the root-relative path, spanning line 1 to
  the first symbol's start − 1 (the whole file when there are no symbols):
  module docstring + header comments + imports + `__all__` head, body capped
  at MAX_BODY_CHARS. It goes through the existing embed/FTS path unchanged
  (embed_text/fts_text work as-is) and takes symbol slot 0 — ids are rebuilt
  per file on every reindex (purge + rewrite in `_write_parsed_file`), the
  MAX edge becomes `symbols[:MAX_SYMBOLS_PER_FILE - 1]`. Closes both the
  facade black hole and the module-docstring gap with one mechanism; the
  "(module)" qual convention already exists for module-level calls
  (codeindex.py:373-381). Cost: +1 sym row per file (~183 for tg-cli —
  negligible), stats counts shift by the same amount; `symbol`/`dupes` see
  module entries (path-unique names — no false dupes).
- **(b) File-level FTS row** (file text beside symbol text, UNION in
  search_symbols): keeps symbols pure but adds schema + search surface.
- **(c) Pseudo-symbol for zero-symbol files only**: smaller blast radius; the
  module-docstring gap for files WITH symbols stays.
- **(d) Hint only**: the `code` miss hint points at text_search for literal
  content — cheapest, the index gap stays.

### Status

Bug recorded 2026-12-31; option (a) owner-approved the same day and
implemented (`d7ad5e2`): the preamble module symbol (slot 0, markdown
skipped), the honest outline on both surfaces with `not_indexed_reason`, and
the `PARSER_GEN` bump to 4 — existing indexes re-parse on the next full run.
Tests: `tests/test_preamble_symbol.py` (7) plus the three existing suites
updated with the new symbol (370 pass, ruff clean). E2E on tg-cli:
`outline tg_cli/agentd_ops.py` shows the module entry; a literal FTS query
for its docstring phrase hits it first. An existing root only gains preamble
symbols after a reindex: tg-cli's `agentd_ops.py` and `harness.py` were
re-indexed 2026-12-31 as the acceptance check; the full re-index ran the
same day on owner's call: 183
files / 3647 symbols, `parser_gen=4-ts` stamped, all 176 python files carry
the preamble module symbol (7 markdown files skipped by design), vectors
3647/3647 on CUDAExecutionProvider. Run started with ~850 MiB free VRAM:
ORT scattered a few nodes to CPU (the usual non-minimal-build warning),
the run completed and the window returned VRAM (≈4 GiB free afterwards) —
effectively the P15 full-window acceptance under starvation, deferred until
now by owner decision.

## P17 — Shared embedding daemon: one model process for all MCP servers (planned 2027-01-02, implemented 2027-01-02; owner-approved)

### Purpose and provenance

2027-01-02, the second-GPU setup live: the owner restarted indexing in a
second session and saw the model land on the RTX 4060 Ti a second time —
nvidia-smi showed 6399 MiB, two ~3.2 GiB copies from two MCP servers. Each
server is its own OS process and an onnxruntime session has no
cross-process sharing, so N active sessions mean N VRAM copies; on the
8 GiB card a third session would not even fit (its EP fails to initialize
and the `cuda` mode raises). The owner asked why the model is not reused
and approved a shared embedding daemon: one process owns the model, every
server connects.

The harness cannot supervise the daemon: opencode starts local MCP servers
once per directory, reloads and restarts them on config change, and has no
supervisor for detached processes; `pool: true` shares only 2026-07-28
protocol connections and shared connections have no roots — the server
indexes the session cwd, so pooling would break per-project indexing. The
daemon is therefore self-managed: lazy spawn by the first client, lease
bookkeeping, idle exit. opencode's only role is the config value.

### Design decisions (locked)

1. **A fifth mode value, `daemon`.** `SEMANTIC_MEMORY_EMBED_DEVICE=daemon`
   routes `embed()` through `embed_daemon.client()`; `_device_kwargs()`
   rejects it (there is no in-process model to build). auto/cpu/cuda/
   ephemeral keep their exact P10/P15 shapes.
2. **Self-managed lifecycle.** The first client that needs a daemon spawns
   it detached (the spawning server's death cannot kill it while others
   still lease it), serialized by a lock file so concurrent first-users
   spawn exactly one. Each client holds one persistent connection = a
   lease; at zero leases the daemon exits at once — the MCP-like
   lifecycle the owner chose on 2027-01-02 (dies with the last user,
   respawns on the next embed) — and returns the VRAM.
   `EMBED_DAEMON_IDLE_MINUTES` is the grace: >0 delays the exit by that
   many minutes, <0 = never. A dead daemon is respawned on the next
   embed.
3. **NDJSON over loopback TCP; float32 vectors as base64.** One JSON
   object per line; hello (token, takes a lease) / embed / ping (no
   lease) / stop. The daemon serializes model calls with a lock; embed
   errors answer `ok: false` without killing the connection.
4. **The state file is discovery and readiness.** `<cache>/semantic-memory/
   embed-daemon/<model|device-hash>.json` (port, pid, token, model, dim,
   provider, device) appears only once the daemon can serve; the token
   authenticates clients (local trust boundary). The key includes the
   pinned device: a different `EMBED_CUDA_DEVICE` is a different daemon.
5. **No in-process fallback.** Daemon mode never builds a RAM copy — the
   owner's requirement. Failure surfaces through the existing embed()
   contract (None → text-only) plus the stats daemon status; the daemon
   itself raises the P10 install hint when the CUDA EP cannot load.
6. **Vectors stay identical to the in-process model.** Same fastembed
   session config and model stamp; hello reports model+dim and the client
   refuses a mismatch (a stale state file from another model cannot leak
   vectors into the index).
7. **The P12 fake hook extends to the daemon.** `EMBED_FAKE=1` serves
   fakevec vectors without importing fastembed — the spawn/respawn tests
   run real subprocess daemons without a model or VRAM.

### Non-goals (deferred)

- No multi-model daemon (one model per daemon, keyed by model+device).
- No cross-machine daemon (loopback only) and no TLS — the token covers
  the local trust boundary.
- No change to auto/cpu/cuda/ephemeral semantics; the plugin bridge stays
  on `auto`.
- The P15 follow-up "embed() does not guard m.embed" stays unapproved —
  the daemon path keeps the same shape.
- No GPU-sharing scheduler: basalt keeps GPU 0 for itself; the daemon
  rides the pinned card.

### Implementation order

1. `config.py`: `EMBED_DAEMON_DIR`, `EMBED_DAEMON_IDLE_MINUTES`,
   `EMBED_DAEMON_SPAWN_TIMEOUT`.
2. `embed_daemon.py`: paths/state file, `DaemonClient` (ensure/connect/
   spawn/embed/ping/stop/status), `DaemonServer` (accept loop, leases,
   idle exit), `serve()`/`main()` (`--serve|--stop|--status`).
3. `embed.py`: the daemon branch of `_active()`, `provider()` (label +
   "(daemon)"), `daemon_status()`, the `_device_kwargs()` rejection.
4. `search.py` stats key `embedDaemon`; `mcp_server.py` + `cli.py` render
   "· daemon:".
5. `tests/test_embed_daemon.py`; docs: README, this plan, CHANGELOG,
   memory bullet.

### Gates and verification

- pytest: 419 passed (397 + 22 new); ruff clean.
- Unit-pinned: hello/embed roundtrip, lease counting both directions,
  embed-without-hello, bad token, stop op, idle exit after the last
  lease (grace timer; 0 = immediate, <0 = never), model mismatch
  refusal, status strings (not running/alive/
  stale), generator-model dimension probe, daemon key by device, spawn
  single-flight (two concurrent clients → one pid, leases 2), kill →
  respawn + retry-after-daemon-death under an open connection, fake E2E
  vectors, embed.py wiring (_active/provider/daemon_status/_device_kwargs,
  embed() degrade-to-None on daemon failure).
- Live acceptance on the owner machine (RTX 4060 Ti): done — recorded in
  the execution notes (server-side spawn, stats surfaces, stop/respawn);
  the lifecycle switch verified live the same day (old daemon stopped →
  VRAM freed → respawn on the next embed logging idle 0.0; a subprocess
  demo confirmed the immediate exit at the last lease).

### Execution notes

- 2027-01-02: implemented per the plan above; the daemon key, lease
  counting and the state-file readiness contract are pinned by
  `test_embed_daemon.py` (18 cases, real sockets, stub/fake models — no
  test loads a model). Live acceptance recorded below once the MCP config
  switch lands.
- 2027-01-02, first test run caught three defects before deployment:
  (1) the startup dimension probe subscripted fastembed's generator
  (`probe[0]` → TypeError; the daemon died after a successful model
  build) — fixed with `next(iter(...))` and a generator-model test;
  (2) `daemon_dir()` read the import-time config snapshot, so a
  runtime-set `SEMANTIC_MEMORY_EMBED_DAEMON_DIR` (tests, launchers) was
  invisible — the live env now wins; the wiring tests grew a spawn guard
  so a missing state file fails fast instead of spawning a real-model
  daemon (the first run did that: two 120 s timeouts); (3) the venv
  launcher hop does not forward CREATE_NO_WINDOW to the base interpreter
  — a console window flashed on every daemon spawn; the respawn now
  prefers pythonw.exe (GUI subsystem, probed console=False).
- 2027-01-02, live acceptance (config switched to daemon, server-side
  spawn) caught four more: (4) the stop-op handler stopped before
  acking — stop() wakes the main thread, which races the handler for
  the ack; under load the process exited first and the CLI reported
  "stop failed" although the shutdown succeeded (GPU 1 freed, state
  gone) — ack-first restored, the test polls for completion instead of
  assuming it; (5) the spawn redirected the child's stderr into the
  same file _log() appends to — two handles, independent positions,
  mutual clobbering (probed: "[daemon] stopped" landed mid-line, the
  "daemon down" line was lost to defect 4's kill) — stderr now goes to
  <key>.stderr.log, the structured log stays <key>.log; (6) the stop
  test's state-survived flake (2 full-suite runs, never isolated): on
  Windows an open reader handle blocks unlink (Python opens without
  FILE_SHARE_DELETE) and _unlink_state swallowed the one-shot
  PermissionError — unlink/replace now retry briefly (_retry_briefly);
  (7) embed.embed() wrapped _active() but not the embed call, so a
  daemon failure ("connection lost" after the killed daemon) raised
  through search to the MCP surface — the owner contract is
  embed()→None + stats status; wrapped, pinned by a wiring test. The
  client also retries once after a lost connection (fresh ensure →
  reconnect/respawn within the same call), so a daemon death no longer
  degrades any embed() at all — pinned by a spawn test.
- 2027-01-02, owner decision: the daemon adopts the MCP-like lifecycle —
  it exits at once when the last lease is released (config default
  EMBED_DAEMON_IDLE_MINUTES 30 → 0; >0 = a grace in minutes, <0 =
  never). Trade-off accepted: after a full close the first embed pays a
  model rebuild (~3–5 s with a warm cache) and config reloads no longer
  stay warm. Pinned by two tests; the base test server moved to
  idle=-1 (never) so protocol tests can still poll after close.
- 2027-01-02, the lifecycle switch's gate run flaked ~1 in 10
  (`test_idle_exit_after_last_lease`, full suite only — green in
  isolation; widening the poll window did not help, so the timer was
  not the culprit). Diagnosed from the shape: the test polled the
  state file and then asserted `_stopping`, but stop() sets that
  event LAST — after the unlink and the log line (the
  teardown-ordering probe) — so under suite IO load the assert could
  land between the unlink and the set, catching the daemon
  mid-teardown. A 12-run hunt loop never reproduced it (~1-in-10 is
  exactly what short hunts miss). Fixed event-first in both idle
  tests — wait on the event, then assert the state gone (the event
  firing proves the unlink completed) — race-free whatever the
  load. Green after: file ×3 + gate 419 + ruff.

## P18 — VRAM hygiene: traffic-idle daemon + spawn only by index creation (planned 2027-01-02, implemented 2027-01-02; owner-approved)

Owner workflow: coding on opencode/semantic-memory, then drawing in
ComfyUI — both on the same RTX 4060 Ti (8 GiB). P17 left the daemon
alive for the life of the sessions (leases), so the card stayed
occupied between work bursts. The owner chose two rules (2027-01-02):

1. **Traffic-idle exit.** The daemon exits `EMBED_DAEMON_IDLE_SECONDS`
   (default 20; `<0` disables) after the last *embedded request* even
   with live leases — between bursts the card comes back. The
   lease-based policy (`EMBED_DAEMON_IDLE_MINUTES`) is unchanged.
2. **Spawn policy.** Only index-creation calls may start a missing
   daemon: `codeindex.index_paths` and the `facts` rebuild/add paths
   keep the default `embed(texts)`; query-side calls (`search._vec`,
   used by facts/symbol/code search) pass `spawn=False` and degrade to
   the text-only (FTS) path while the daemon is down — a search must
   not pay the spawn cost or hold VRAM. A connected-but-idle daemon is
   still ridden for free.

Respawn on the next index operation is the existing contract (state
file + lock single-flight + the within-one-call retry); a query-side
`ensure(allow_spawn=False)` raises DaemonError when the daemon is
missing and embed()'s contract turns it into None.

### Non-goals (deferred)

- The plugin bridge now rides the daemon too (same-day follow-up): the
  plugin spawn env gains `SEMANTIC_MEMORY_EMBED_DEVICE=daemon` (the
  device pin rides along in process.env like every other variable, so
  the state key matches the MCP daemons) — the bridge's local CUDA copy
  (~3.2 GiB) is gone. The registry's idle reap (default 10 min,
  `SEMANTIC_MEMORY_IDLE_MS`) now only avoids accumulating Python
  processes. Plugins load at startup, so the change lands on the next
  opencode restart.
- No per-call lease release: a spawn per embed is 3–5 s, worse than a
  lease.

### Gates and verification

- pytest: 425 passed (419 + 6 new); ruff clean.
- Unit-pinned: traffic-idle exit with a live lease, reset by a new
  embed, `<0` disables; spawn-policy guard (query embed never reaches
  the spawn path, index embed does; client embed with
  allow_spawn=False raises when the daemon is absent).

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
- Any MCP tool-surface change — tool count stays 20 (P13 exception:
  `code_dupes`, the 21st tool, owner-approved 2026-12-30).

## Closed (records preserved elsewhere)

- **P7 — FTS stemming + F5 per-subquestion coverage** — planned 2026-12-09,
  implemented 2026-12-09 (`a207ac6`). Full plan, locked decisions and
  acceptance criteria: git history at `a207ac6`; outcome in CHANGELOG.md,
  the `bench/usefulness.md` run log and `memory/semantic-memory.md`.
- **Gate fix: the node plugin test** — decided 2026-12-07, implemented
  2026-12-08 (`84971b3`). Plan, alternatives and execution note: git history
  at `482fcc8`; outcome in CHANGELOG.md and `memory/plugin.md`.
- **P5 — drift alerts on edit** — planned 2026-12-07, implemented 2026-12-08
  (`b62120b`, plus the `patch`-rename follow-up `482fcc8`). Full plan, locked
  decisions, E2E matrix and execution notes: git history at `482fcc8`;
  outcome in CHANGELOG.md and `memory/plugin.md`.
- **FIX_BUGS_PLAN.md** (Phases 0–6, the 2026-11-23 usefulness review) — all
  phases implemented; the file was deleted 2026-12-31 after a phase-by-phase
  verification against the code. Full text: git history at `8d36667`. Its two
  deliberate deviations live on in the code: `MIN_VECTOR_SIM` is 0.45, not
  0.30 (measured gibberish-to-short-fact cosine 0.39–0.53), with
  `MIN_VECTOR_STRONG_SIM` 0.70 guarding vector-only hits that share no query
  token (the floor is also recorded in `memory/measurement.md`); and
  sqlite-vec ANN is unwired — brute-force NumPy is the only backend,
  `index_stats` warns above `ANN_WARN`, the `vec` extra stays reserved. One
  planned item never landed: the `SCAN_TTL` recall guard — its goal (no tree
  hashing on recall) is met by the bridge's `open_db(scan_code=False)` plus
  the single-connection serve instead.