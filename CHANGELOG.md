# Changelog

## Unreleased

- **Daemon VRAM hygiene (`EMBED_DAEMON_IDLE_SECONDS`, P18)**: the daemon
  now exits 20 seconds after the last embedded request even with live
  leases (owner workflow: coding and ComfyUI share the same 4060 Ti),
  and only index-creation calls may spawn a missing daemon — query-side
  searches pass `spawn=False` and degrade to text-only while the daemon
  is down. `<0` disables the traffic timer. Same-day follow-up: the
  plugin bridge rides the daemon too (`SEMANTIC_MEMORY_EMBED_DEVICE=daemon`
  in the plugin spawn env) — its local ~3.2 GiB CUDA copy is gone;
  lands on the next opencode restart (plugins load at startup). Tests:
  +6 (425 passed), ruff clean, plugin node-tests green.
  Owner-directed 2027-01-02.

- **Shared embedding daemon (`SEMANTIC_MEMORY_EMBED_DEVICE=daemon`, P17)**:
  N MCP servers used to mean N in-process model copies — each session's
  server built its own Qwen3-0.6B session (~3.2 GiB of VRAM each on the
  RTX 4060 Ti), because an onnxruntime session has no cross-process
  sharing. The fifth device mode routes every embed() through
  `embed_daemon` instead: one detached daemon process owns a single
  resident CUDA session on the pinned card and serves all servers of all
  sessions over a loopback NDJSON protocol (float32 vectors as base64).
  The lifecycle is self-managed — the harness has no supervisor for this
  and restarts its MCP servers per directory and on config reload: the
  first client spawns the daemon (lock-serialized, single-flight;
  detached, so the spawning server's death cannot kill it while others
  still lease it), discovery is a state file in the XDG cache
  (port/pid/token; it appears only once the daemon can serve), each
  client connection is a lease, and at zero leases the daemon exits at
  once — the MCP-like lifecycle the owner chose (it dies with the last
  user; the next embed respawns it) — returning the VRAM.
  `SEMANTIC_MEMORY_EMBED_DAEMON_IDLE_MINUTES` is the grace: >0 delays
  the exit by that many minutes, <0 = never. A dead daemon is respawned
  on the next embed; failure surfaces through the existing embed()
  contract (None)
  plus a new stats daemon status — there is no in-process fallback,
  daemon mode never builds a RAM copy. Stats: the provider renders
  "CUDAExecutionProvider (daemon)" and index_stats/cli stats append
  "· daemon: pid N · device D · alive". Owner-directed 2027-01-02 (two
  sessions had put two copies on the 8 GiB card). Tests:
  `test_embed_daemon.py` (22: protocol/leases/stop, idle policy (0 =
  immediate, <0 = never), generator-model probe, spawn single-flight
  + kill→respawn + retry-after-daemon-death on fake vectors, embed.py
  wiring incl. the degrade-to-None contract).

- **Pinned CUDA device for embeddings (`SEMANTIC_MEMORY_EMBED_CUDA_DEVICE`)**:
  a multi-GPU box can point every CUDA embedding session at one card — the
  `cuda` master, `auto`'s detected one and the ephemeral window's — with the
  0-based index nvidia-smi lists devices in; fastembed forwards it to
  onnxruntime as the CUDAExecutionProvider `device_id` option. Unset keeps
  fastembed's default (device 0), so single-GPU machines are unaffected; the
  `cpu`/`ephemeral` at-rest masters never touch CUDA, there the index only
  reaches the window. `auto` with the index set keeps its degrade-to-CPU
  shape — the index is simply unused when the EP cannot load. Owner-directed
  2027-01-02 (second-GPU setup: the embedding stack rides the quiet RTX
  4060 Ti while GPU 0 stays the game server's). Verified live: the ephemeral
  window's Qwen3-0.6B session landed on device 1 (nvidia-smi: +3.2 GiB and
  100% util there, GPU 0 untouched; 64 texts in 2.1 s; VRAM back to ~110 MiB
  of idle-context residual 1.2 s after the window closed). Tests:
  `test_embed_device.py` (+5), `test_embed_ephemeral.py` (+1).

- **Preamble (module) symbol + honest outline for symbol-less files**: every
  indexed file now carries one synthesized `kind="module"` symbol spanning its
  preamble — module docstring, header comments, imports, `__all__`, or the
  whole file when it has no definitions — so the text a per-symbol index never
  saw became searchable: re-export facades and constants-only modules (tg-cli's
  `agentd_ops.py`, `harness.py`, `harness_prompts.py`) are no longer black
  holes for `code_search`, and every file's module docstring joined FTS and
  vectors. Markdown is skipped — its sections own the content. The preamble
  takes symbol slot 0; ids are rebuilt per file on every reindex, so the shift
  stays inside the file. `PARSER_GEN` bumped to 4: existing indexes re-parse on
  the next full run. `file_outline`/`outline` no longer call an indexed
  symbol-less file "not indexed" — they report what the index knows (lines,
  bytes, summary) or, for a real miss, the walk gate that excluded the path
  (`codeindex.not_indexed_reason`). Found via the tg-cli data-flow mapping
  (PLAN.md "BUG" section, option (a), owner-approved 2026-12-31). Tests:
  `test_preamble_symbol.py` (7); the exact-count and outline-list cases in the
  existing suites move with the new symbol (370 pass).

- **Ephemeral VRAM window (P15)**: `SEMANTIC_MEMORY_EMBED_DEVICE=ephemeral`
  keeps the embedding model in RAM at rest and copies it into VRAM only while
  indexing runs — `codeindex.index_paths` wraps its chunk loop in
  `embed.vram_window()` (runs below `SEMANTIC_MEMORY_VRAM_MIN_TEXTS`, default
  32 = the measured break-even, stay on the CPU master), and the outermost
  close drops the CUDA session (`del` + `gc.collect()`; measured: the driver
  reclaims weights and arenas within ~0.5 s, a separate process can
  `cudaMalloc` the freed volume). Depth is per-thread: queries and facts —
  including one served during a background rebuild — never ride the window.
  An unloadable CUDA EP degrades to the CPU master for the process lifetime.
  `stats`/`index_stats` gain `embedMode` + `embedGpu` (idle|loaded|degraded,
  None outside ephemeral); text surfaces append `· gpu:`; `embedProvider`
  keeps its P10 meaning. `auto`/`cpu`/`cuda` unchanged. Tests:
  `test_embed_ephemeral.py` (16).

- **Plugin bridge: no console window on Windows**: the plugin's one and only
  `spawn` (index.ts, the per-directory `semantic_memory.bridge` interpreter)
  passed `{cwd, env}` only; Windows allocates a console window for a spawned
  console app unless `windowsHide` is set, so every cold bridge spawn (first
  prompt after the 10-minute idle stop, or a backoff restart) popped a window
  titled with the venv python path. `windowsHide: true` (CREATE_NO_WINDOW)
  suppresses it and is a no-op elsewhere; stdio stays piped and the
  registry/idle/restart logic is untouched.

- **`code_dupes` as the 21st MCP tool (P13)**: the copy-paste detector that
  has lived in `search.find_dupes` and the CLI `dupes` command since `6720698`
  is now an MCP tool. `code_dupes` returns cross-file candidates — symbols
  sharing a name whose normalized bodies reach the `minSim` gate (default
  `CODE_DUPE_SIM` 0.60) — as review candidates, not verdicts; debt vs
  by-design is the caller's judgement, so the tool never pre-filters. Params
  follow `code_search` (`scope` default `source`, `minSim`, `path`, `k`,
  `format`); `format: "json"` returns the engine result. Pure presentation
  over `find_dupes` — no engine change. Owner decision 2026-12-30 lifted the
  "tool count stays 20" non-goal for this feature (the 21st tool); baseline /
  trend / `review_brief` integration deferred. Tests: 5 MCP handler cases in
  `test_dupes.py`; the two tool-count assertions move 20 → 21.

- **Usefulness T4 driver: async rebuild contract (F6)**:
  `bench/usefulness_stale.py` expected the pre-P11 synchronous
  `index_rebuild` (grepped the response for "rebuilt") and re-searched
  mid-rebuild, so its verdict FAILed with the product behaving per contract.
  The driver now polls `index_stats` until the indexing line clears
  (bounded, 60 s) and grades the async shape ("started in background");
  the T4 rubric notes that progress reads do not count against the
  5-call discovery budget. Re-run verdict: PASS (polls=1). Product code
  untouched; the 2026-12-30 Mode B sweep (11/11) is recorded in
  `bench/usefulness.md`.

- **Markdown section index (P8)**: `.md` files join the symbol index — one
  ATX heading outside a fenced code block = one `section` symbol, extent
  heading-to-next-same-or-higher-heading (EOF when none), fence state
  tracked line by line; setext headings and frontmatter are out.
  `code_search`/`file_outline`/`project_map`/`review_brief` cover
  decision registries and docs with the same hybrid machinery as code
  (exact-token FTS + Qwen3 vectors, dedupe, scoping, staleness); markdown
  has no call graph, so callers/callees/references never see sections.
  `memory/*.md` stays in `SKIP_DIRS` — the facts layer owns those files.
  The size cap is per extension: code stays at 220 KB, markdown gets
  `MD_MAX_FILE_BYTES` (2 MB, env `SEMANTIC_MEMORY_MD_MAX_FILE_BYTES`).
  E2E on tg-cli: 7 markdown files → 476 sections indexed in 8.9s
  (incremental, GPU); exact "п192" hits the registry section; a Russian
  prose question ranks the relevant PROPOSALS.md section #1 via the
  vector branch. Tests: 21 in test_markdown_index.py (parser extents,
  fences, decoration, caps, env override, search surface).

- **Index observability & async rebuild (P11)**: `index_rebuild` now
  returns immediately — the run happens in a background thread and
  publishes progress to `meta.index_progress` after every chunk commit
  (P9 substrate), readable from any process through WAL. `index_stats`
  and `cli stats` grow `indexing` (done/total files, mode, pid, elapsed
  seconds; null when idle), `indexingElapsedS` and `indexError`. A
  second `index_rebuild` while a live run exists is refused with that
  run's progress (single-runner guard, pid liveness check); a dead-pid
  key means an interrupted run — the next call clears it and resumes
  over the committed chunks by hash. A failed background run clears the
  progress key and records `meta.index_error` instead of dying silently.
  `code_search`/`recall` add an index-level staleness note
  (`index: N stale files — consider index_rebuild()`) on top of the
  per-hit hints; searches never error on staleness. Tool count stays
  20. E2E on tg-cli: async start in 0.02s, guard refused the duplicate,
  progress polled from a second connection and from `cli stats` in a
  third process, mid-run search answered, key cleared on completion.
  Unit tests: 7 in test_index_observability.py (stubbed embed);
  test_freshness adapted to the async tool (waits for the run).
  Test-harness fix found on the way: test_like_filters and
  test_token_efficiency read SEMANTIC_MEMORY_DB at run time after
  import-time writes — a later module's import could point either at
  the other's database; both now re-set the env in setUpClass.

- **Bench: greptasks grep-side fixed on Windows**: rg prints paths as
  `.\dir\file` (backslashes, `.\` prefix) on Windows; the harness regex
  stripped only the `./` (slash) prefix, so `.\` survived and the
  `\`→`/` normalisation turned hits into `./dir/file` — every grep-side
  gate failed (recall, false positives, first-call, summary, stale-live)
  while the semantic-memory side was green. The regex now strips both
  prefix forms; bench/test_greptasks 8/8 OK, bench/test_quality 9/9 OK.

- **GPU auto-detect for embeddings (P10)**: with a discrete GPU,
  embedding now runs on it with zero configuration — fastembed's
  default `cuda=Device.AUTO` selects `CUDAExecutionProvider` when the
  installed onnxruntime is built with CUDA, falling back to CPU with a
  warning otherwise (a GPU-less machine sees no change). New
  `SEMANTIC_MEMORY_EMBED_DEVICE` env override: `auto` (default), `cpu`
  (force CPU EP), `cuda` (require the GPU — raises with the install
  command instead of degrading silently; `cuda` and `providers` are
  mutually exclusive in fastembed, the mapping respects that).
  `embed.provider()` reports the provider actually in use; `stats` /
  `index_stats` / `cli stats` grow an `embedProvider` field, so "did
  this index run on the GPU?" has an answer. Vectors are
  device-independent up to fp rounding: switching devices does not
  reset the index and does not change the model stamp. GPU runtime is
  a documented manual step (README): `onnxruntime-gpu[cuda,cudnn]`
  replaces the CPU package — the two distributions conflict.
  Explicit `cuda` also verifies the provider after construction:
  fastembed catches EP failures internally and falls back to CPU with
  a warning, so construction alone cannot be trusted — the check
  raises instead (pinned by a unit test). Measured on an RTX 5070 Ti
  with Qwen3-Embedding-0.6B: cpu/gpu vectors match at cos 1.000 on a
  4-text gate (incl. Russian), warm query p95 0.021 s (gate 0.20 s;
  CPU was 0.68–0.9 s — the bench latency gate that failed on CPU is
  green on GPU: recall p95 0.0226 s, bench/test_quality 9/9 OK).
  Runtime findings: the CUDA provider DLL loads cuBLAS, so the bare
  `[cuda]` extra alone is not enough (cuBLAS ships with `[cudnn]`);
  cuDNN itself proved optional for embedding-only transformer models
  (`[cuda]` + cuBLAS loads the provider and embeds correctly).

- **Light unit tests: stubbed embeddings, features only (P12)**: the
  unit suite was model-bound — every indexing test loaded the 2.3 GB
  Qwen3 model in-process and `test_cli`'s 28 subprocesses reloaded it
  each time (~22 min total). New `semantic_memory/fakevec.py`:
  deterministic bag-of-words hashing into 64 dims (sha256-derived,
  never `hash()` — salted per process), exposed through the
  `SEMANTIC_MEMORY_EMBED_FAKE=1` env hook in `embed.py`; `tests/
  embedstub.py` turns it on at module import. All 16 embedding-touching
  test modules now run on fake vectors — no model load, no inference,
  identical vectors across processes (CLI subprocesses inherit the flag
  through `dict(os.environ)`). Quality/latency questions stay in
  `bench/test_quality.py` with the real model (untouched). Suite:
  **297 tests in ~27 s** (was 289 in ~9-22 min); proven with a
  nonexistent `SEMANTIC_MEMORY_MODEL` — the run does not touch it.

- **Streaming index writes (P9)**: the embed+write phase of `index_paths`
  runs in chunks of `config.EMBED_CHUNK` (128 texts) instead of one
  whole-index `embed.embed` call: each chunk embeds, writes the parsed
  files whose symbols all fall inside the embedded prefix and commits.
  Consequences: `cli index` reports progress (`N/M files` on stderr);
  an interrupted run loses at most one chunk and resumes by hash —
  committed files are skipped via the unchanged-file path; a short
  batch drops only that chunk's vectors (the index_root re-embed pass
  recovers them) instead of the whole run; per-chunk commits keep
  write-lock holds short for co-processes (`busy_timeout`). On
  interrupt the parser-generation stamp is set only when no
  old-generation rows are stored, so resume never trusts a stale
  parse. Pinned by `tests/test_index_streaming.py` (7 tests: chunking,
  partial commit + resume, stale-rows-no-stamp, chunk-local vector
  drop, progress callback, zero-symbol file flush, index_root
  forwarding).

- **Default embedding model → Qwen3-Embedding-0.6B (1024-dim)**: the
  multilingual MiniLM-L12-v2 (384) was weak cross-lingually — a Russian
  prose question against an English-identifier index fell through to
  scattered ~0.015-score FTS doc matches. `config.MODEL_NAME` now
  defaults to `Qwen/Qwen3-Embedding-0.6B` (fastembed; ~2.3 GB model
  cache). Vectors belong to the model: the index database is stamped
  with the model name (`meta.embedding_model`) and reset on mismatch,
  so two models' vectors can never share a table and an env/default
  switch migrates itself (the index is disposable — facts rebuild from
  `memory/*.md`, code from the worktree). Pinned by
  `test_model_mismatch_resets_and_stamps`.
- **Fill test keys on query coverage, not match count**: a candidate
  counted toward the adaptive vector-branch skip (P1.4) whenever its
  name was among the FTS candidates — a question in another language
  that shares common words with docstrings across the whole index
  "filled" the answer with prose noise and never saw the meaning
  branch. Now a candidate counts only when its indexed text
  (qual/sig/body/doc — the fields `fts_text` concatenates) covers
  >= `min(2, n)` of the query's content tokens and at least half of
  them: scattered single-word matches are weak and run the vectors; a
  literal phrase or identifier match keeps the fast path (bench
  VectorCostTest green unchanged; new ProseFillTest/LiteralFillTest
  pin both sides in unit tests).
- **facts.lint apply removed near-duplicates despite the contract**:
  `exact[topic] = dup_nums` aliased the live set the near-duplicate
  loop mutates, so `apply=True` deleted near-dups too ("apply removes
  exact duplicates only" — the documented contract). The Qwen3
  default exposed it: cos("Same decision.", "Different decision.")
  >= DEDUPE_SIM 0.92 (MiniLM scored below — the old test passed
  vacuously), and lint apply removed 2 bullets instead of 1. Fixed
  with a copy; the regression test stubs the vectors so the
  near-duplicate fires deterministically on any model or none.

- **Fact-side FTS stemming + per-subquestion coverage (P7)**: `fact_fts`
  switches to SQLite's porter tokenizer (`porter unicode61 remove_diacritics
  2`), so prose questions match on morphology — "floors" hits a fact about
  the "floor", and "secret"/"redaction" regain their bridge to
  "secrets"/"redacted" (the Q-B trade-off the P3.1 run log named: the real
  fix was FTS analysis, not stopword tuning). `sym_fts` stays exact-token
  `unicode61`: code identifiers are already fragment-split, and every
  documented loss was fact-side. `SCHEMA_VERSION` "1" → "2" — the existing
  reset machinery is the whole migration (the index DB is disposable; facts
  rebuild from the tracked `memory/*.md`), pinned by a v1→v2 test that
  builds the old tokenizer string by hand. Compound fact queries ("Who
  calls X, **and** why Y?") now split on explicit markers (", and " / " and "
  / "; " / ", ") into at most three subqueries — but only when every clause
  carries ≥2 content tokens after stopword filtering, so OOV questions never
  split and the nonsense gate holds — and the per-subquery rankings merge
  round-robin, deduped, capped at the caller's `k`: output size never grows,
  each half of a compound question gets a slot, and the split is a
  deterministic string heuristic with no model calls. Bench: facts
  recall/precision@5 0.875 → **1.00**, MRR 0.927 (the documented delta
  against the pre-P3.1 0.9375 is one rank swap — "memory directory follows
  cwd" keeps recall but slips to rank 2 because `conventions:1` now stems
  into the query legitimately); code and decisions numbers identical;
  Mode B re-run **11/11** with T9's `#measurement:8` on the first facts call
  (finding F5 resolved — the coverage guarantee is structural, not corpus
  luck).
- **Recognize the `patch` tool (OpenCode v2.4.4 renamed `apply_patch`)**:
  `WRITE_TOOLS`/`reindexTools` now list `patch` next to `apply_patch` and
  `editedPaths` parses `patchText` for both names (schema and `*** … File:`
  grammar unchanged), so a `patch` call reindexes and drift-alerts like any
  other write tool. The core exposes `patch` only for GPT-family model ids
  and hides it otherwise (edit/write then), which is why the tool was absent
  from non-GPT sessions; verified live on v2.4.4 by aliasing the local
  backend under a `gpt-` model id — the event carries `tool: "patch"` with
  input `{patchText}` and the alert queued as designed. Edit/write input now
  arrives as `path` (the existing `filePath ?? path ?? file_path` fallback
  already covered it, live-confirmed). Plugin tests 23/23 on node 20 and 22.
- **Drift alerts on edit (P5)**: after `edit` / `write` / `apply_patch`, the
  plugin asks the bridge which recorded decisions govern the edited files and
  nudges when they do. New batch bridge command `decisions_for` (a `paths`
  list; ≤10 paths checked, ≤3 decisions per file; path route only, so it works
  with `scan_code=False` — a miss is silence, not an error). The plugin queues
  a bounded, one-shot `<drift-alert>` block for the next context hook: ≤3 files
  × ≤3 decisions, ~200-char bullets, its own boundary, "a nudge, not a block".
  Default **on** (`driftAlerts: false` opts out); dedup window `driftDedup`
  `"session"` | `"turn"` | `"edit"` defaults to `"turn"` (unknown falls back),
  via a 512-entry LRU key set. Multi-file `apply_patch` is in scope — all
  headers parsed and deduped, `*** Move to:` renames alert on the post-rename
  path — and absolute edit/write paths are relativized against the session's
  project directory. Pure helpers (`editedPaths`, `formatDriftAlert`,
  `driftKey`) live in `lib.mjs` with `lib.d.mts` declarations; the MCP tool
  count stays 20. Tests: 4 in-process bridge cases (`BridgeDecisionsForTest`),
  bridge smoke lines (governed hit, 12-path cap, empty paths), 5 plugin helper
  tests — 248 unit OK, 23/23 plugin on node 20 and 22.
- **Plugin test gate: the fake-clock fix + a loud conditional runner**:
  `tests/plugin/bridges.test.mjs`'s fake clock dropped `every` when
  rescheduling an interval, so every interval fired exactly twice and died —
  the periodic sweep never re-fired and "the periodic sweep drops idle
  bridges" failed deterministically. Broken since birth (test + harness born
  in `3563f01`, 2026-11-23; the CI `plugin` job added in `8d36667` has faced
  it ever since) and invisible locally because the gate silently skipped —
  dev machines need no JS runtime (OpenCode embeds Bun). The one-line fix
  keeps `every` on reschedule: 18/18 on node v20.19.0 and v22.12.0. New
  `tests/plugin/run.sh` gates locally: node → `node --test` (explicit test
  files — `node --test <dir>` scans fine on 20 but treats the dir as a module
  on 22+), else bun → `bun test`, else a visible `SKIP (no JS runtime; CI
  enforces)`. CI's `plugin` job is unchanged and remains the guarantee.
- **`uninstall.py` — the cross-platform uninstaller**: a pure-stdlib Python
  port of the old `uninstall.sh` with the same flags and the same
  dry-run-by-default plan, so Windows no longer needs the manual steps the
  README used to list. Process lookup uses `ps` on Linux/macOS and the native
  API on Windows (Toolhelp32 snapshot plus each process's command line read
  from its PEB via `ctypes` — no PowerShell, no external dependencies); the
  memory backup is a Python `tarfile` archive instead of the `tar` shell-out;
  the JSONC config surgery is the same code the sh script embedded as a
  heredoc, now importable. Hardened after review: a config that is not valid
  UTF-8 is skipped with a note instead of crashing the run; quoted Windows
  paths match the server pattern; only a top-level `plugins` array is edited
  and only an exact package reference counts (no substring false positives, no
  nested or commented-out arrays); a locally modified tracked plugin copy is
  removed with `git rm -f`; on Windows `--purge` refuses to delete the venv the
  uninstaller runs from; both `opencode.json` and `opencode.jsonc` are
  recognized at each target. Covered by `tests/test_uninstall.py` (config
  removal with backup and balance guard, server/bridge process matching
  including an end-to-end detect-and-kill on Windows, flag precedence,
  plugin-copy removal, config-target selection, robustness guards).
  `uninstall.sh` is removed — `uninstall.py` is the only uninstaller.
- **`review_brief` — the reviewer's checklist in one call (P4.3, 20th
  tool)**: pass the files you touched (from git; diff parsing stays out of
  scope) and each file comes back with the symbols it defines and their
  signatures, the call sites of those symbols split tests vs source (the
  `--scope` path logic), the recorded decisions governing the file
  (`decisions_for`'s path route), and index freshness with the
  `index_rebuild` step when stale — the composition that used to be five
  hand-composed calls (`symbol`, `callers`, `decisions_for`,
  `index_stats`, `file_outline`). New `search.review_callers` matches a
  symbol by qual and bare name in one query (method calls record the
  receiver's "qual", so a single-column match misses them), deduped by call
  site. Bounded to 10 paths per call, 15 symbols per file, 6 call sites per
  symbol and 3 decisions per file — caps stated in the tool description.
  Text and JSON views; the README threshold list now includes the P4.2
  `decisions_for` gate (0.80) it had been missing.
- **Compliance validation: offline gate + Mode B T11 (P4.2)**:
  `decisions_for` now has both proof layers. The offline gate adds a
  `decisions` group to the facts bench (`bench/test_quality.py`,
  `bench/queries.json`, fixture `bench/fixtures/facts_topics/governance.md`):
  path- and symbol-governance queries against known governing facts, plus a
  superseded-bullet trap and a dead-path trap that must govern nothing —
  recall@k/precision@k floor 0.80, measured 1.00/1.00 with the existing
  facts metrics unchanged (0.875/0.875/0.875). Mode B gains task T11: a
  fresh fixture root with a planted violation (`src/retry.py`'s fixed
  one-second sleep against the recorded exponential-backoff decision) and a
  clean file (`src/limits.py` governed by the never-bypass rate-limiter
  decision); the rubric requires the governing decision cited, the
  violation flagged, and the clean file passed — no blanket-violation
  sweep. The run scored 11/11 with all three hard gates; the fixture-side
  regression tasks (T5–T8, T10) and the stale flow (T4) re-verified on the
  grown fixture, session A (T1–T3, T9) re-verified on the repo itself.
- **`decisions_for` — the compliance query (P4.1)**: new tool (the 19th)
  inverts `fact_links`: "which decisions govern this file or symbol?" — the
  behavioral-sanity query behind refactoring and code review. A fact governs
  a file when one of its resolved links equals the file (exact, P3.2
  semantics) or when the fact body names the file path as a token that
  resolves under the same rules, so ambiguous bare names and dead paths
  govern nothing. A symbol governs through its owning file(s) — resolved
  like the `symbol` tool — plus facts naming any matched qual as a dotted
  token, case-insensitively; with both `path` and `symbol`, the symbol is
  narrowed to the path and the two governances union. Resolution stays
  query-time (the P3.2 precedent: no stored link table, links follow file
  moves), and superseded/archived bullets never govern because the fact
  table holds only active ones. Each hit carries `via` (`link`/`mention`)
  and `total` reports what `k` dropped. An ungoverned file is a real
  answer, not an error: miss guidance distinguishes paths that exist
  nowhere from known-but-ungoverned files, and an indexed symbol with no
  recorded decision says the gap is in memory.
- **Exact-key bootstrap hint; session-scoped staleness documented (P3.3,
  P3.4)**: module-level constants are assignments, not symbols, so an unknown
  exact key bootstraps in two steps — memory (`recall`/`facts_search`)
  supplies the name, `text_search` pins its location. The README states that
  chain (and that `code_search` covers symbols, not assignments), and
  `code_search` closes it at query time: when the query carries an ALL_CAPS
  identifier token (4+ chars) that appears in none of the hits'
  caller-visible text or paths, the answer ends with one bounded line —
  `exact keys/identifiers live outside the symbol index — use text_search` —
  mirrored as a `hint` key in the JSON view. Queries without such a token,
  queries whose hits carry it, and the empty-result path are unchanged. The
  README also documents the session-scoped index refresh: every fresh server
  process refreshes the index at startup, so staleness only arises inside a
  long-lived session — the normal MCP deployment shape — and
  `index_rebuild(path=...)` is the in-session refresh that needs no restart.
- **Honest fact links for non-code files (P3.2)**: `fact_links` advertised
  yaml/toml/json/md/txt paths but resolved only against the code-indexed
  `file` table, so a bullet naming `config/app.yaml` linked to nothing.
  `_file_link` now dispatches on the extension: code extensions resolve
  against the index exactly as before — table-first, exact-then-unique-suffix,
  so links follow the index state — while non-code extensions resolve by
  exact-path existence under the recorded project root, gated by the code
  walk's directory rules (`SKIP_DIRS`, hidden directories outside the
  whitelist), `SKIP_SUFFIXES` and `safe_path`. One stat per token, no walk;
  bare non-code basenames stay unresolved (v1, exact-path only). The
  `facts_search` description no longer claims links go "into the code index".
- **Lexical noise floor for search (P3.1)**: `query_tokens` drops a small
  curated set of English stopwords from FTS matching, so an out-of-vocabulary
  question cannot ride "is"/"the"/"to" into an answer; a query that is all
  stopwords keeps its raw tokens, so literal stopword searches still work.
  The same filtering feeds the vec-only strong-sim check, removing spurious
  shared tokens there. `recall`'s `Nothing matches ...` miss guidance now
  also reaches the default text view, not just the JSON payload. The broader
  collision rule planned alongside this was implemented, measured and dropped:
  exact-token FTS has no stemming, so prose questions routinely share exactly
  one token form with their answer ("floors"/"floor"), and the rule dropped
  legitimate hits without improving the OOV case.
- **Project memory usefulness (P2.4)**: new `recall` tool (18th tool) answers
  "where is it and why did we decide this?" in one round trip: facts and code
  symbols are searched with the same query and returned as separate sections
  (`Facts:` / `Code:`; JSON keys `facts` / `code`), each keeping its own
  provenance — a fact never enters the code ranking, and no symbol stands in
  for a decision. Fact bullets now link into the index at query time
  (`search.fact_links`): path-like tokens resolve to indexed files (exact path
  first, then a unique basename suffix; ambiguous or unresolvable tokens link
  to nothing) and dotted tokens to symbol quals, case-insensitively, so a
  bullet naming `src/service.py` or `Store.load` carries `links` into the code
  index — no schema bump, and links follow the index state instead of a
  rebuild stamp. `facts_search` hits carry the same links; `topic`/
  `excludeTopics` scope the facts side only; `recall` works inside `batch`
  through the dispatch registry; the CLI gained `semantic-memory recall
  "query"`. Memory tooling stays useful without exact keyword memory: a miss
  names the topics that exist and the call to try next.
- **Large-index vector scalability (P2.3)**: vector tables now have an explicit
  memory policy. Within `SEMANTIC_MEMORY_VEC_CACHE_FLOATS` (default 20M
  float32 ≈ 80 MB) a table is stacked once per index generation with a single
  `frombuffer` view over the joined BLOBs — a memcpy instead of millions of
  Python floats — and kept in an LRU cache of at most
  `SEMANTIC_MEMORY_VEC_CACHE_ENTRIES` filter variants. Over budget the table is
  never stacked: the scan streams it in `SEMANTIC_MEMORY_VEC_STREAM_ROWS`-row
  chunks (default 4096) through a bounded top-k heap, so memory stays at one
  chunk at any index size and a 200k-symbol index behaves like an 8k one.
  Ranking is exact either way. `index_stats` gains a `vectorMode` field
  (`cached`/`streaming`/`off`) and the above-`ANN_WARN` warning now names the
  actual scan shape and points at `text_search`/`fast` mode instead of a
  generic brute-force scare. Bench: an over-budget 8000-vector table streams in
  0.07 s with a ranking identical to the cached scan; exact queries still never
  scan. The `vec` (sqlite-vec) extra stays reserved for a future ANN backend.
- **Optional tree-sitter parsing for non-Python languages (P2.1)**: new
  `codeparse_ts.py` parses JavaScript/TypeScript (incl. TSX), Go, Rust, Java,
  Kotlin, C/C++, Ruby and PHP with real tree-sitter grammars when the new
  `treesitter` extra is installed: symbols come from node types, call edges
  from call nodes, and text inside comments or strings can never become a
  call. Non-Python files now record references (the heuristic parser recorded
  none), Rust macros are marked as macros, and C/C++ out-of-line definitions
  keep their namespace (`util::run` → `util.run`). Python keeps its `ast`
  path, C# has no binding and keeps the heuristics, and without the extra
  every language falls back to the heuristic parser, so all tools keep
  working with coarser output. `index_stats` reports the active parser mode,
  and the parser stamp flips with availability, so installing or removing the
  extra rebuilds the index. CI gains a fallback job that runs the unit tests
  with base dependencies only. Kotlin is best-effort: its grammar recovers
  some class declarations into error nodes.
- **Adaptive vector search (P1.4)**: `code_search` runs the vector branch only
  when exact tokens cannot fill the answer — the fill test counts distinct
  symbol names, since `dedupe` keeps one hit per name — so exact queries skip
  the query embedding and the whole-matrix scan and cost the same on a large
  index as on a small one; weak FTS still falls back to vectors. New `fast`
  argument (CLI `--fast`): bm25 ranking only, no vectors and no model
  inference. Bench on a synthetic 8000-vector index: exact query 0.008 s with
  zero vector scans, paraphrase still scanned (0.17 s); the quality gates stay
  green (code recall@k 1.0, MRR 1.0).
- **Grep-equivalent benchmark suite (P2.2)**: `bench/greptasks.py` runs 10 tasks
  where grep traditionally wins — exact strings, regexes, config keys,
  YAML/JSON/TOML files, markdown, a hidden directory, a large fixture and a
  crowded name — plus a stale-index group and a crowding-ranking group. Both
  sides run against the same copied fixture tree: the MCP side drives the real
  `text_search`/`code_search` handlers, the grep side shells out to ripgrep or
  GNU grep. The report covers recall@k, MRR, token count, latency, false
  positives and whether the first call already carries the evidence. The new
  CI gate `bench/test_greptasks.py` asserts recall@k/MRR 1.0 per task, zero
  false positives, token p95 ≤ 200, latency p95 < 2 s, flagged stale hits with
  live text, and the implementation ranked above its test double; the grep
  comparison is skipped when neither rg nor grep is on PATH.
- **Tool descriptions clarify limits (P1.2)**: `code_search` now says exact
  literals, regexes and config keys belong to `text_search`; `references` is
  indexed symbol-reference search, not text search; `file_outline` and
  `project_map` state they cover indexed files only; `index_stats` is the
  freshness check to run before trusting symbol results. A schema test pins the
  key phrases so the boundaries cannot drift.
- **Configurable index coverage (P1.1)**: the symbol walk honours optional
  include/exclude globs — `SEMANTIC_MEMORY_INDEX_INCLUDE` /
  `SEMANTIC_MEMORY_INDEX_EXCLUDE` (same glob syntax as `text_search`, exclude
  wins) — plus `SEMANTIC_MEMORY_INDEX_DOT_DIRS` (which hidden directories are
  indexed; empty means none) and `SEMANTIC_MEMORY_INDEX_EXT` (extra
  `.ext=language` pairs). Re-indexing drops files that fall out of coverage,
  partial rebuilds respect the globs, `index_stats` reports the active globs,
  and the empty-result hint lists the real dot-directories instead of a fixed
  pair. Everything the index does not take stays `text_search`'s job.
- **code_search scoping and ranking**: optional `scope` (`all` default,
  `source`, `tests`), `glob`/`excludeGlob` (same syntax as `text_search`) and
  `dedupe` (default true). Test/bench/fixture paths (`tests/`, `test_*.py`,
  `*.spec.ts`, `conftest.py`, …) are deprioritized in the default ranking —
  visible, but below comparable source hits — and `scope` filters them in SQL
  before rank fusion. `dedupe` collapses hits sharing a symbol name to the
  best one, so an implementation outranks a same-named test helper. The CLI
  gains `--scope`, `--glob`, `--exclude-glob` and `--no-dedupe`.
- **Actionable staleness**: stale results now say what to do. `code_search`,
  `symbol`, `callers`, `references`, `file_outline` and `project_map` append one
  line per stale file — `stale: file changed since index; call
  index_rebuild(path="...")` (missing files get `index_rebuild()` without a
  path) — and the JSON carries the same hint as a structured `stale` list
  (`path`, `action`, `reason`). `index_stats` appends the same call to its
  freshness summary. Refreshing a stale file with `index_rebuild(path=...)`
  works mid-session, no server restart.
- **code_search previews**: optional `previewLines` (1-12) and `previewTopN`
  (1-3, default 1) attach the first source lines of the top hits — live when the
  file is fresh, the indexed snapshot when stale — so "how is this implemented?"
  is often answerable in one call. `compact` suppresses previews; the default
  answer is unchanged. Bad values are rejected with a message, and JSON hits
  carry a structured `preview` field.
- **text_search**: new MCP tool (count is now 17) — literal (default) or regex
  search over live project files with `file:line` output, `contextLines`,
  `path`/`glob` scoping and caps (`maxMatches` 100, 32 KB output budget, 1 MB
  per file, long lines clipped). Honors `.gitignore` and `config.SKIP_DIRS`;
  hidden paths need `includeHidden: true`; binary files are skipped. It never
  touches the index, so it works on a fresh checkout before anything is indexed.
- **Index location (breaking)**: per-root code indexes live in the XDG cache
  (`$XDG_CACHE_HOME/semantic-memory/<root-hash>/<root-hash>.db`), never in the
  worktree. Support for a legacy `<root>/.indexes/<root-hash>.db` is removed: it
  is no longer read, warned about or migrated, and `semantic-memory migrate-index`
  is gone. Keep an index by copying it to
  `$XDG_CACHE_HOME/semantic-memory/<root-hash>/<root-hash>.db`, or reindex the
  root. `SEMANTIC_MEMORY_DB` and `SEMANTIC_MEMORY_INDEX_DIR` override the location.
  The unused `config.INDEX_DIR` alias is removed; use `config.index_dir(root)` or
  `config.db_path(root)`.
- **Init/uninstall**: `python init.py --exclude-index` is gone, since indexes are no
  longer written in the worktree. `uninstall.sh` removes the shared XDG cache unless
  `--keep-indexes`. `gc` and the CLI report the resolved cache location.
- **Freshness**: indexed files store `mtime_ns` and `indexed_at`; search results
  mark files changed or deleted since indexing as stale snapshots. Index databases
  now carry a schema version; a database from another schema is discarded and
  rebuilt from `memory/*.md` and the source tree instead of migrated in place.
- **Reindex**: `index_rebuild` and the CLI/bridge reindex commands accept a single
  source file as well as a directory.
- **Miss diagnostics**: `symbol` misses show nearest indexed names and, within
  bounded scan limits, likely unindexed or stale files with a reindex hint.
- **Filters**: every substring filter (`code_search.path`, `project_map.path`,
  the `symbol_by_name` name fallback) escapes SQL LIKE wildcards through
  `search.like_contains`/`search.like_prefix`, so `_`, `%` and `\` match literally
  instead of broadening the search to unrelated files.
- **Token efficiency (breaking output default)**: `symbol` now returns a header,
  signature and doc only; request `body: true` or `body: "full"` for the indexed
  body. New `maxLines` cap, `lines: [start, end]` absolute range (clamped to the
  symbol; stale files show `[snapshot]` plus a reindex hint) and literal `path`
  filter. All bodies in one call share `SEMANTIC_MEMORY_SYMBOL_RESULT_MAX_LINES`
  (default 160). The CLI keeps its full-body default.
- **Token efficiency**: `code_search.compact` emits one line per hit (also
  `--compact` in the CLI), and the new `batch` tool runs up to 8 calls with
  deduplication, per-call error isolation and a shared `maxResultChars` budget
  (default 20000). MCP tool count is 14.
- **Call graph**: `callees` now reports `file:line  name [kind]` instead of bare
  names — the definition site of an indexed target, the call site for an external
  one. The `call` table gained additive `callee_qual` and `kind` columns, so
  `self.m` / `cls.m` / `this.m` are stored as `Class.m` and `callers("Class.m")`
  finds both explicit chains and receiver calls; a bare callee is additionally
  matched by symbol name, so `store.load(...)` points at `Store.load`.
  `name!(...)` is recorded as a macro. Parsing noise is dropped: comments and
  strings are masked before the call scan, definition lines are not treated as
  calls, enum variants (`Copy(Place),`) and Rust match-arm patterns are not calls
  (a guard such as `if pred(p) =>` keeps its calls), and duplicate call sites are
  collapsed. A `parser_gen` stamp in the index meta forces one full reparse after
  a parser change, so rows written by an older parser are replaced rather than
  carried forward; a partial rebuild leaves the stamp stale and the next full
  rebuild advances it.
- **Facts usability**: new `topics_list` (the topics in `memory/*.md` with a count of
  their active facts) and `facts_list` (a topic read in file order, no relevance
  ranking). Archived and `superseded` bullets stay in the files as history and are
  never indexed, so both hide them by default; `includeArchive` / `--archived`
  shows them tagged `[archived]` and `[superseded <date>]`, numbered
  `#topic:archiveN` so the ids of searchable bullets stay stable. A `facts_search`
  miss now names the topics that exist (bounded, honouring `topic` and
  `excludeTopics`) and the call to try next instead of "No facts match the query.",
  and `facts_add`'s description states the conventions it applies (one bullet per
  fact, automatic `(YYYY-MM-DD)` prefix, topic file created on demand, duplicate
  skipped unless `force`, secrets redacted best-effort). CLI parity:
  `semantic-memory topics` and `facts --list [--topic t] [-k N] [--archived]`. MCP
  tool count is 16. `facts.known_topics` returns topic names instead of file paths,
  so topic lookup and fuzzy resolution no longer see absolute paths.
- **JSON answers**: every read tool accepts `format: "json"`, which returns the
  structured data its text view is rendered from instead of rendered text — the
  two views cannot drift, because the handlers produce both from one `ToolResult`.
  Argument-validation errors are JSON too (`{"error": "..."}`) when JSON was
  requested. Write tools stay text-only. `index_stats` now reports `warnings` (a brute-force
  vector scan above 50k symbols, symbols without a vector) in both views. It also
  reports the opened DB path and byte sizes, stored git head/time, oldest/newest
  indexed timestamps, and mtime-based stale/missing counts (default
  `freshness: true`); `deep: true` adds unindexed file counts and sorted paths
  (capped at 50). JSON carries the full record, while text keeps its old output
  and appends only actionable `freshness:` / `unindexed:` lines. CLI
  `stats [--deep] [--no-freshness]` prints the full record.

## 0.2.0 — 2026-11-23

Breaking defaults and facts format; see the upgrade note in the README.

- **Retrieval**: vector-only fact hits below `MIN_VECTOR_SIM` (0.45) are dropped
  before RRF fusion; `facts_search` accepts `excludeTopics`/`minSim` and reports
  `via` (`fts`, `vec`, `both`). Nonsense queries no longer inject random facts.
- **Writes**: every write goes through `facts.add_fact()` with normalized-text
  and vector dedupe plus secret redaction. `force=True` bypasses the check.
- **Facts lifecycle**: new bullets are dated `(YYYY-MM-DD)`; `## Archive` and
  `superseded` bullets remain in git but are not indexed or injected. Added
  `memory_lint` (MCP tool 13) and `cli lint [--apply]` / `cli gc`.
- **Code index**: module-level calls are indexed with `sym_id = NULL` and shown
  as `(module)`; all identifier refs are stored, so late definitions are found.
  Duplicate purge removed. `file_read`/`index_rebuild` now use `config.safe_path()`.
- **Performance**: the bridge no longer hashes the tree on `recall`/`add`/`stats`;
  only `reindex` scans. `index_stats` warns above `config.ANN_WARN` symbols.
  Index GC removes orphaned `.indexes/*.db` files.
- **Plugin**: `captureChat` and `distill` default to `false`; `inject` stays on
  with `excludeTopics: ["chat", "state"]` and a similarity floor. The bridge
  restarts with bounded backoff, `admitted` is capped at 512, and the distill
  prompt is redacted.
- **CLI**: `--k`/`-k`, `--min-sim`, `--exclude-topic`, `lint`, `gc`; fact commands
  refresh the index from `memory/*.md` automatically.
- **Measurement**: offline retrieval gates in `bench/test_quality.py` and a
  reporting-only A/B harness in `bench/ab.py`; CI on Linux/Windows, Python 3.10/3.12.
- **Packaging**: `pyproject.toml`, installable with `pipx install .[embeddings]`.

Upgrade note: users who want the old automatic capture/distill behavior must set
`captureChat: true, distill: true` explicitly. Old undated bullets keep working
and are backfilled from the file mtime on the next index rebuild.
