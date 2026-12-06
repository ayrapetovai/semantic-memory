# Semantic-memory MCP improvement plan

## Purpose

Make semantic-memory useful as an MCP tool for LLMs without pretending it can replace `grep`/ripgrep.

The tool should remain the best option for navigation: finding symbols, reading signatures and docs, tracing callers/callees, understanding file structure, and recalling project decisions. It should not compete with `grep` on exact literals, regexes, config files, comments, hidden directories, unsupported file types, or raw context.

## Short verdict

`grep`/ripgrep is the more reliable general-purpose tool. semantic-memory is more useful for oriented code exploration, structured symbol output, call-graph questions, persistent memory, and token-efficient answers.

If the LLM can have only one tool, use `grep`. If both are available, use semantic-memory first for “where/how does this work?” questions, then use `grep` when exact text, regex, config keys, literals, hidden files, or raw line context are needed.

## Current comparison

| Task | Better tool | Notes |
|---|---|---|
| Exact identifier or string | `grep` | Exact and predictable; MCP ranking/tokenization can miss exactness. |
| Regex, config keys, comments, literals | `grep` | MCP indexes selected code symbols, not arbitrary text. |
| “Where is X implemented?” with unknown vocabulary | semantic-memory | Hybrid FTS + vector search over symbols. |
| Function signature, doc, body | semantic-memory | `symbol`, `file_outline`, compact structured output. |
| Callers, callees, references | semantic-memory | Structured graph; `grep` sees only textual occurrences. |
| Project memory and decisions | semantic-memory | Facts/topics have no `grep` equivalent. |
| Hidden directories and unsupported files | `grep` | MCP only indexes selected extensions and selected dot-directories. |
| Large monorepo | `grep`/LSP | MCP vector search is brute-force and warns above 50k symbols. |
| Immediate raw context | `grep` | `grep -C` returns matching lines directly. |
| Token efficiency for orientation | semantic-memory | Returns symbol metadata instead of raw match dumps. |

The main gap: `code_search` currently returns `file:lines + qual + kind + signature/doc`, not raw code context. To read the code, the LLM usually needs another `symbol` or `file_read` call. `grep` gives matching lines immediately.

## Default MCP answer format

MCP answers must be rendered as human-readable `text` by default. JSON is only an opt-in structured format for callers that explicitly pass `format: "json"`.

This applies to every read tool, including `code_search`, `symbol`, `callers`, `callees`, `references`, `file_outline`, `file_read`, `project_map`, facts/topics tools, `text_search`, and future read tools. Tool descriptions and examples should make text the default, and JSON fields should be understood as optional structured output only when requested.

## Priority P0 — highest impact

### P0.1 Add literal/regex text search

**Status: done** — implemented as a separate `text_search` tool (17th tool) in
`semantic_memory/textsearch.py`: literal default, case-insensitive, basic
`.gitignore` support, hidden paths behind `includeHidden`, caps at 100 matches /
32 KB output / 1 MB per file.

**Problem**

`code_search` cannot reliably answer exact text queries:

- exact string literal
- config key
- regex
- comment text
- YAML/JSON/INI/TSX/JSX strings
- raw context lines
- hidden or non-indexed files

**Change**

Add a live text-search path inside the MCP server.

Preferred design: add a new `text_search` tool.

Tool shape:

```json
{
  "name": "text_search",
  "description": "Literal or regex search over live project files with line numbers and optional context.",
  "inputSchema": {
    "pattern": "string",
    "literal": "boolean",
    "regex": "boolean",
    "path": "string",
    "glob": "string",
    "contextLines": "integer",
    "maxMatches": "integer",
    "maxBytes": "integer",
    "includeHidden": "boolean",
    "caseSensitive": "boolean",
    "format": "text | json"
  }
}
```

Implementation requirements:

- Search live files, not the SQLite index.
- Respect the same path safety rules as other tools.
- Use line-number output: `file:line: text`.
- Return optional context lines: `before` and `after`.
- Cap total bytes and matches to avoid flooding the LLM.
- Avoid binary files.
- Keep behavior predictable: `literal` and `regex` should be explicit.
- Skip large generated files, unless the user explicitly opts in.

Alternative if the MCP tool count must stay at 16:

- Extend `code_search` with:
  - `mode: "symbol" | "text"`
  - `literal: boolean`
  - `regex: boolean`
  - `contextLines: integer`
  - `glob: string`

This keeps tool count unchanged, but makes `code_search` harder to describe and less clean. A separate `text_search` tool is preferable.

**Acceptance criteria**

- Can find exact config keys such as `MIN_VECTOR_SIM`.
- Can find regex patterns such as `def _reset_schema`.
- Can find raw line context around matches.
- Returns line numbers and truncated but useful results.
- Does not depend on shell access or external `rg`.
- Works for files not indexed by the symbol index, such as `.md`, `.toml`, `.ini`, `.yaml`, generated text files, and hidden files when requested.

### P0.2 Add small preview/snippet to `code_search`

**Status: done** — implemented as `previewLines` (1-12) + `previewTopN` (1-3,
default 1) on `code_search`: numbered source lines under the top hits, live when
fresh and indexed-snapshot when stale, `compact` suppresses them, bad values are
rejected, JSON hits carry a `preview` field, and the default answer is unchanged.

**Problem**

`code_search` is token-efficient, but it often forces a second round trip:

1. LLM calls `code_search`.
2. LLM sees `file:lines + qual + signature/doc`.
3. LLM calls `symbol` or `file_read` to read the actual body.

This is useful for orientation, but weak for answer quality when syntax is needed.

**Change**

Add optional preview lines to `code_search`.

Possible API:

```json
{
  "previewLines": "integer",
  "previewTopN": "integer"
}
```

Recommended behavior:

- Default: no preview, to preserve the current token-efficient behavior.
- Optional: preview the first 3–5 lines of the top 1–3 hits.
- `compact` should disable previews.
- JSON output should include a `preview` field per hit.

If changing defaults, measure first: previews should not turn `code_search` into a grep dump.

**Acceptance criteria**

- The LLM can often answer a simple “how is this implemented?” question in one tool call.
- Default output remains human-readable `text`; JSON is only used when explicitly requested.
- Preview size remains bounded.
- The default answer remains compact.
- JSON output exposes the preview in structured form.

### P0.3 Make stale results actionable

**Status: done** — stale results append `stale: file changed since index; call
index_rebuild(path="...")` (missing files get `index_rebuild()` without a path),
the JSON carries the same hint as a structured `stale` list (`path`, `action`,
`reason`), and `index_rebuild(path=...)` refreshes mid-session without a restart.

**Problem**

The MCP connection is long-lived. The index is built on first use, but files may change after that. Search results can be marked stale, but the LLM may not know what to do.

Current behavior is close to correct, but weak in usability:

- `[stale: file changed]` appears in symbol results.
- JSON may include freshness metadata.
- The LLM may still answer from stale code.

**Change**

Make stale handling explicit and actionable.

Add to stale output:

```text
stale: file changed since index; call index_rebuild(path="...")
```

Also add structured fields:

```json
{
  "freshness": "stale",
  "action": "index_rebuild",
  "path": "file.py"
}
```

Longer term, consider automatic single-file reindex for stale hits during read tools, but only after measuring latency and behavior.

**Acceptance criteria**

- Stale search/symbol/reference/file-outline results include an explicit `index_rebuild` hint.
- JSON output exposes freshness state.
- Tests verify that stale files do not produce silent stale answers.
- A changed file can be refreshed with `index_rebuild(path=...)` without restarting the MCP server.

### P0.4 Improve search scoping, path filtering, and ranking

**Status: done** — `code_search` gained `scope` (`all`/`source`/`tests`),
`glob`/`excludeGlob` and `dedupe` (default true). Test/bench/fixture paths are
deprioritized in the default ranking (`config.CODE_TEST_PENALTY`) and filtered
in SQL before rank fusion; the CLI gains `--scope`, `--glob`, `--exclude-glob`
and `--no-dedupe`.

**Problem**

Literal queries can be crowded by tests, benchmarks, fixtures, and generated symbols. This hurts confidence when the implementation file is the intended answer.

Current limitations:

- `path` is a substring filter.
- Tests and benchmark symbols can outrank implementation files.
- There is no source/test scope.
- There is no glob filtering.
- Results may contain too many near-duplicate symbols from the same file.

**Change**

Add optional scoping and ranking improvements.

Possible API:

```json
{
  "scope": "source | tests | all",
  "glob": "src/**/*.py",
  "excludeGlob": "tests/**",
  "dedupe": "boolean"
}
```

Recommended default:

- Keep current default behavior initially to avoid surprising users.
- Add optional `scope` and `glob`.
- Deprioritize obvious test/bench/fixture paths in default ranking, but keep them visible when explicitly requested.
- Diversify top results across files.
- Prefer implementation files over tests for the same symbol name when confidence is comparable.

**Acceptance criteria**

- A query for a production function does not return only test helpers.
- `glob` filters behave predictably.
- `scope: "tests"` can intentionally search tests.
- Results are deduplicated enough to remain readable.
- Existing exact-token behavior remains intact.

## Priority P1 — important after P0

### P1.1 Expand coverage beyond code symbols

**Status: done** — `text_search` (P0.1) is the coverage layer for non-symbol
files. The symbol index gained configurable coverage: include/exclude globs
(`SEMANTIC_MEMORY_INDEX_INCLUDE`/`SEMANTIC_MEMORY_INDEX_EXCLUDE`), hidden
directories (`SEMANTIC_MEMORY_INDEX_DOT_DIRS`) and extra extensions
(`SEMANTIC_MEMORY_INDEX_EXT`). The walk, partial rebuilds and the unindexed
report all honour the globs; re-indexing drops newly uncovered files; the
split is documented in the README and reported by `index_stats`.

**Problem**

The symbol index intentionally searches code symbols, but LLMs often ask about project files that are not symbol-indexed:

- config files
- markdown
- YAML/JSON
- TOML
- shell scripts
- generated files
- hidden directories
- plugin files

**Change**

Use `text_search` as the coverage layer for non-symbol files.

Also consider configurable index coverage:

- include/exclude patterns
- optional hidden directories
- additional extensions
- ignore rules that match the user’s expectations

But do not turn the symbol index into a full filesystem index. Keep symbol indexing narrow and text search broad.

**Acceptance criteria**

- Config and docs queries are handled by text search, not symbol search.
- Hidden directories are searchable when explicitly requested.
- The symbol index remains focused on source symbols.
- Coverage behavior is documented and predictable.

### P1.2 Clarify tool descriptions and limits

**Status: done** — the `code_search`, `references`, `file_outline`,
`project_map` and `index_stats` descriptions now state their boundary: exact
literals, regexes and config keys (and any non-code file) go to `text_search`,
`references` is indexed symbol-reference search, the outline/map tools cover
indexed files only, and `index_stats` is the freshness check to run before
trusting symbol results. A schema test pins the key phrases; README and
CHANGELOG match.

**Problem**

Tool descriptions can overpromise:

- `references` sounds like arbitrary text occurrence, but it is symbol-reference search.
- `code_search` sounds like general search, but it is symbol-level search.
- `project_map` only reports indexed files.
- Empty results may be due to stale index, unsupported file type, hidden path, or relevance floor.

**Change**

Update tool descriptions so the LLM knows when to use grep/text search instead of symbol search.

Suggested wording:

- `code_search`: “Use for finding symbols by name, behavior, or paraphrase. Not for exact literals or regex; use text_search/grep.”
- `references`: “Where indexed symbol references appear. For arbitrary text occurrence, use text_search/grep.”
- `file_outline`: “Structure of an indexed file. Unindexed files may return no outline.”
- `project_map`: “Indexed files only. Hidden and unsupported files are omitted.”
- `index_stats`: “Use to check index freshness before trusting symbol results.”

**Acceptance criteria**

- Tool descriptions clearly separate symbol search, reference search, text search, memory search, and freshness.
- LLMs can choose the correct tool from descriptions alone.
- README and CHANGELOG reflect the same behavior.

### P1.3 Add better freshness UX for long-lived MCP servers

**Status: partial** — approach 1 (explicit hints) shipped with P0.3; lazy
single-file reindex, read-tool refresh and a watcher remain open.

**Problem**

The MCP server may keep a SQLite connection for the lifetime of the harness session. If files change during a session, symbol answers can be stale unless `index_rebuild` is called.

The plugin reindexes after edits, but the MCP server itself does not necessarily refresh on every request.

**Change**

Consider one of these approaches:

1. Explicit hint in stale results, from P0.3.
2. Lazy single-file reindex when a stale hit is requested.
3. Reindex changed files on selected read tools.
4. Optional watcher or periodic refresh.
5. Reindex before answer if the file changed and the request budget allows it.

Recommended first step: implement explicit hints, then measure whether automatic refresh is needed.

**Acceptance criteria**

- Stale results are not silently treated as fresh.
- Freshness state is visible to the LLM.
- Refreshing changed files is cheap and reliable.
- Large repositories do not trigger full-tree rescans unless necessary.

### P1.4 Reduce vector-search cost

**Status: done** — the vector branch in `search_symbols` is adaptive: exact
tokens that fill the answer (counted as distinct symbol names, since dedupe
collapses one hit per name) skip the query embedding and the whole-matrix
scan, so an exact query costs the same on a large index as on a small one;
weak FTS still falls back to vectors, and `fast`/`--fast` restricts a search
to bm25 ranking with no model inference at all. Reranking of candidates is
RRF fusion, which needs no vector scores when the vectors never run; ANN
backends remain P2.3. Bench: exact query on 8000 vectors 0.008 s with zero
scans, paraphrase still scanned (0.17 s); code recall@k 1.0, MRR 1.0.

**Problem**

`search_symbols` currently runs the vector branch even when FTS already has strong results. On large repositories, this is expensive because vector similarity is brute-force.

**Change**

Make vector search smarter:

- Use FTS first when the query has strong exact token matches.
- Use vectors to rerank FTS candidates instead of scanning all embeddings.
- Use vectors only when FTS results are weak or fewer than requested.
- Add a `fast` mode.
- Consider ANN/indexed vector search eventually, such as `sqlite-vec` or another backend.

**Acceptance criteria**

- Common exact queries remain fast.
- Paraphrase queries still benefit from vector search.
- Large repositories do not repeatedly scan all vectors for simple exact queries.
- Recall and latency measurements improve without sacrificing answer quality.

## Priority P2 — longer-term improvements

### P2.1 Improve non-Python parsing

**Status: done** — `codeparse_ts.py` parses JavaScript/TypeScript (incl. TSX),
Go, Rust, Java, Kotlin, C/C++, Ruby and PHP with real tree-sitter grammars when
the optional `treesitter` extra is installed (`pip install .[treesitter]`):
symbols, call edges and references come from node types, comment and string
text can never become a call, Rust macros are marked as macros, and non-Python
files now record references (the heuristic parser recorded none). Python keeps
its `ast` path, C# keeps the heuristics, and without the extra every language
falls back to the heuristic parser. `index_stats` reports the active parser
mode, and the parser stamp flips with availability, so installing or removing
the extra rebuilds the index. CI runs a fallback job without the extra to keep
the heuristic path green. Kotlin is best-effort (its grammar recovers some
class declarations into error nodes).

**Problem**

Python parsing is precise via AST. Non-Python languages use heuristic brace/definition-line parsing. This produces approximate symbols and call edges.

**Change**

Add optional tree-sitter support for:

- TypeScript/JavaScript
- Go
- Rust
- Java/Kotlin
- C/C++
- Ruby
- PHP

This would improve:

- symbol extraction
- references
- callers/callees
- file outlines
- search ranking

**Acceptance criteria**

- Python behavior remains unchanged.
- Non-Python symbols become more accurate.
- Optional dependency behavior is clear when tree-sitter is unavailable.
- Call graph quality improves on fixtures.

### P2.2 Expand benchmarks against grep

**Status: done** — `bench/greptasks.py` runs 10 tasks (exact string, regex,
config keys, YAML/JSON/TOML, markdown, hidden directory, large fixture,
crowded name) plus a stale-index group and a crowding-ranking group, driving
`text_search`/`code_search` through the real MCP handlers and rg or GNU grep
against the same copied fixture tree. The report covers recall@k, MRR, token
count, latency, false positives and first-call evidence (one tool call is
enough to answer). `bench/test_greptasks.py` is the CI gate: recall@k/MRR 1.0
per task, zero false positives, token p95 ≤ 200, latency p95 < 2 s, stale hits
flagged with live text showing the new content, implementation ranked above
its test double. Fixtures live outside `config.SKIP_DIRS` (`docs/`, `data/`)
because `memory/` and `vendor/` are skipped by design.

**Problem**

Current quality gates measure symbol recall, facts precision, latency, and some head-to-head comparisons. They do not fully measure the actual coding-agent workflows where grep wins.

**Change**

Add benchmark cases for:

- exact string search
- regex search
- config keys
- YAML/JSON/TOML files
- markdown memory files
- hidden directories
- stale indexes
- large fixtures
- test/bench crowding
- token budget per query
- number of tool calls needed to answer
- answer quality, not only retrieval recall

**Acceptance criteria**

- Benchmark reports both MCP and grep results for the same task set.
- Metrics include recall@k, MRR, token count, latency, false positives, and stale-answer rate.
- CI can catch regressions in grep-equivalent tasks.
- Improvement decisions are based on measurable task outcomes.

### P2.3 Make large-index scalability explicit

**Status: done** — vector search now has an explicit memory policy instead of a
warning-only story. Within `VEC_CACHE_FLOATS`
(`SEMANTIC_MEMORY_VEC_CACHE_FLOATS`, default 20M float32 ≈ 80 MB) a table is
stacked once per index generation with a single `np.frombuffer` view over the
joined BLOBs — a memcpy instead of millions of Python floats — and kept in an
LRU cache of at most `VEC_CACHE_CAP` filter variants
(`SEMANTIC_MEMORY_VEC_CACHE_ENTRIES`). Over budget the table is never stacked:
`_stream_topk` scans it in `VEC_STREAM_ROWS`-row chunks
(`SEMANTIC_MEMORY_VEC_STREAM_ROWS`, default 4096) through a bounded top-k heap,
so memory stays at one chunk at any index size. Ranking is exact either way.
`stats` gains `vectorMode` (`cached`/`streaming`/`off`), surfaced by
`index_stats` and the CLI, and the above-`ANN_WARN` warning now names the
actual scan shape and points at `text_search`/`fast` mode. ANN backends stay
reserved behind the `vec` extra; incremental embedding updates already existed
(`index_paths` embeds only changed files, `index_root` heals missing vectors).
Bench: an over-budget 8000-vector table streams in 0.07 s with a ranking
identical to the cached scan; exact queries still never scan.

**Problem**

The vector table currently holds embeddings in SQLite and brute-force scans them. It warns above 50k symbols, but the warning alone does not solve the problem.

**Change**

Add one or more of:

- ANN index for embeddings
- SQLite extension for vector similarity
- vector-search fallback mode without embeddings
- lazy embedding for top candidates
- chunked embedding cache
- better memory caps and eviction
- incremental embedding updates

**Acceptance criteria**

- Repositories above 50k symbols remain usable.
- Memory usage is bounded.
- Vector-search latency improves.
- Users receive clear guidance when embedding search is disabled or degraded.

### P2.4 Improve project memory usefulness

**Status: done** — the `recall` tool (18th tool) answers "where is it and why did
we decide this?" in one round trip: facts and code symbols are searched with the
same query and returned as separate sections (`Facts:` / `Code:`, JSON keys
`facts` / `code`), each keeping its own provenance (`via`, freshness) — a fact
never enters the code ranking, and no symbol stands in for a decision. Fact
bullets link into the index at query time (`search.fact_links`): path-like tokens
resolve to indexed files (exact path first, then a unique basename suffix;
ambiguous or unresolvable tokens link to nothing) and dotted tokens to symbol
quals, case-insensitively, so a bullet that names `src/service.py` or
`Store.load` carries `links` into the code index — no schema bump, links follow
the index state instead of a rebuild stamp. `topic`/`excludeTopics` scope the
facts side only, `recall` works inside `batch` through the dispatch registry, and
the CLI gained `semantic-memory recall "query"`. Not taken: batch presets (the
generic `batch` already composes recall) and context-based topic extraction
(topics stay file state, surfaced by `topics_list`).

**Problem**

Facts are valuable, but code search and memory search are separate. LLMs often need both when working on an issue: “what did we decide?” plus “where is the implementation?”

**Change**

Consider:

- combined `batch` presets for facts + code search
- a `recall` tool that searches facts and code together
- better topic extraction from current context
- stronger linking between facts and files/symbols
- facts search returning source file references where useful

Be careful not to mix facts and code in one ranked list unless the answer format remains clear.

**Acceptance criteria**

- `batch` can answer “where is it and why did we decide this?” in fewer calls.
- Facts do not pollute code search rankings.
- JSON output separates facts from code hits cleanly.
- Memory tooling remains useful without requiring exact keyword memory.

## Implementation order

1. Done — added `text_search` (separate tool, P0.1).
2. Done — added preview/snippet support to `code_search` (P0.2).
3. Done — added actionable stale hints and freshness fields (P0.3).
4. Done — added path glob/scoping, test demotion and name dedupe (P0.4).
5. Done — updated tool descriptions, README and CHANGELOG (P1.2).
6. Done — grep-equivalent task suite, MCP-vs-grep report and CI gate (P2.2).
7. Done — adaptive vector branch + `fast` mode; exact queries never scan the vectors (P1.4).
8. Done — configurable index coverage; hidden and non-code files go through `text_search` (P1.1).
9. Done — optional tree-sitter parsing for non-Python languages (P2.1).
10. Done — large-index vector scalability: bounded streaming scan over the cache budget, LRU matrix cache, mode-aware warnings (P2.3).
11. Done — project memory usefulness: `recall` tool (facts + code, separate sections), fact→file/symbol links at query time, CLI `recall` (P2.4).

## Non-goals

- Do not replace `grep`.
- Do not replace LSP for precise navigation/refactoring.
- Do not index binary files by default.
- Do not search all files as symbols.
- Do not remove freshness markers without making stale behavior actionable.
- Do not make `code_search` return full bodies by default.
- Do not default MCP answers to JSON.
- Do not force large repositories to embed every symbol before search works.

## Success metrics

The improvements should reduce tool-call churn and improve answer quality:

- Fewer follow-up `symbol` calls after `code_search`.
- Fewer cases where the LLM falls back to `grep` for symbol-search tasks.
- Better handling of exact literals, regexes, and config keys.
- Lower false confidence from stale or unsupported results.
- Lower latency on large repositories.
- Clearer tool selection from descriptions alone.
- Benchmarks that measure answer quality, token cost, and stale-answer rate.
