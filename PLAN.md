# Semantic-memory feature implementation plan

## 1. Source and scope

This plan is an implementation roadmap.

The source observations were:

- stale indexed ranges after an uncommitted edit;
- `.indexes/*.db{,-wal,-shm}` pollution in target repos;
- excessive token use from `symbol` and parallel code searches;
- noisy call-graph output;
- unhelpful empty `facts_search` results;
- prose-only MCP output and weak `index_stats`.

The implementation goal is to make retrieval trustworthy and cheaper without regressing the current low-overhead design.

### Guiding decisions

- Content freshness must be based on file state, not git HEAD alone: uncommitted edits were the actual failure case.
- Do not rescan the whole tree on every tool call. Use stored metadata, lazy freshness checks, explicit `index_rebuild`, and the plugin's existing post-edit reindex hook described in `FIX_BUGS_PLAN.md §4.1`; this plan introduces no new hook mechanism.
- Do not automatically edit a user's tracked `.gitignore`. Prefer moving the index out of the worktree; if legacy storage remains, warn or use `.git/info/exclude` only with opt-in.
- Keep text output as the default. Add structured JSON as an explicit option.
- Keep MCP, CLI, and bridge behavior aligned where practical, but prioritize MCP because that is where the observed problems occurred.

### Relation to `FIX_BUGS_PLAN.md`

`FIX_BUGS_PLAN.md §4.3` deferred the XDG cache index move to keep the cwd default for compatibility. This plan supersedes that single decision: Phase 2 implements the XDG cache default with legacy fallback and migration. `FIX_BUGS_PLAN.md §4.1` stays in force — the MCP server scans once per process, and freshness comes from `index_rebuild` plus the plugin's post-edit reindex hook, not from per-call rescans.

## 2. Feature decisions

| Area | Decision | Rationale |
|---|---|---|
| Freshness metadata | Implement | Highest correctness value. Hash already exists; add mtime/indexed_at/stale reporting and better miss diagnostics. |
| Auto-reindex every call | Reject | Too expensive. Add single-file rebuild, freshness flags, and rely on the plugin's post-edit reindex hook instead. |
| Index location | Implement XDG cache default with legacy fallback/migration | Removes worktree pollution without mutating user source files. |
| `.git/` index storage | Defer | Worktrees/submodules make `.git` a file in some repos; XDG cache is simpler and safer. |
| Auto-edit `.gitignore` | Reject | Mutating user source is risky. Use warning or `.git/info/exclude` opt-in. |
| Compact `symbol` | Implement | Clear token win. Keep explicit full-body access. |
| Compact `code_search` | Implement narrowly | Current output is already body-free; add a one-line mode rather than replacing default format. |
| `batch` tool | Implement after compact symbol | Useful mainly if per-call output is bounded. |
| Call graph cleanup | Split into two phases | `file:line` for callees is easy; reliable non-Python parse requires parser work and forced reindex. |
| `path` on `symbol` | Implement | High value and low cost, but LIKE wildcards must be escaped. |
| Facts list/topics tools | Implement | Primitives already exist. |
| Structured JSON output | Implement after data shapes stabilize | Avoid duplicating formatters twice. |
| Richer `index_stats` | Implement | Index size is easy; dirty counts reuse freshness helpers. |

## 3. Cross-cutting architecture work

### 3.1 Add a freshness helper module

Create `semantic_memory/freshness.py`.

Responsibilities:

- Given a DB connection and relative file path, return freshness state.
- Read from `file.hash`, `file.mtime_ns`, `file.indexed_at`.
- Compare stored `mtime_ns` with `os.stat(path).st_mtime_ns`.
- Optionally verify content hash when mtime differs.
- Return a dict such as:

```python
{
    "path": "semantic_memory/search.py",
    "indexed": True,
    "stale": False,
    "reason": None,              # "mtime_changed", "hash_mismatch", "missing", "not_indexed"
    "indexed_at": "2026-11-30T12:00:00Z",
    "mtime_ns": 1764500000000000000,
}
```

Read-only tools should not silently update DB metadata. Hash correction/mtime refresh belongs in `index_rebuild`.

### 3.2 Add a shared SQL LIKE escaper

**Status: done** (2026-12-01). Implemented in `search.py` as `like_escape`,
`like_contains` and `like_prefix`, wired into `code_search.path`,
`project_map.path`, the `symbol_by_name` prefix fallback and `file_map`; covered by
`tests/test_like_filters.py`. The `topic:`/`file:`/`hash:` patterns are entirely
literal constants with no user-supplied part, so they stay unescaped. `symbol.path`
is wired too (Phase 3).

Current path filters use `LIKE "%value%"` with unescaped `%` and `_`. In SQLite, `_` is a single-character wildcard. This caused unrelated plugin files to match `semantic_memory/` filters.

Add a helper, probably in `semantic_memory/search.py` or a small `sqlutil.py`:

```python
def like_contains(value):
    escaped = value.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
    return "%" + escaped + "%", "\\"
```

Use it for:

- `code_search.path`
- `project_map.path`
- new `symbol.path`
- `search.symbol_by_name` prefix fallback (`qual LIKE` / `name LIKE`)
- facts topic filters in `facts.py`, including `meta` keys such as `topic:%`
- any other substring filter built from user input

For patterns with a fixed literal prefix or suffix, escape only the user-supplied part and concatenate the literal parts afterwards; do not pass the whole pattern through the escaper.

### 3.3 Add tool result objects

Refactor `mcp_server.call_tool()` so handlers first produce data, then a formatter renders text or JSON.

Suggested shape:

```python
class ToolResult:
    data: object
    text: str
```

Phased approach:

1. Add `ToolResult` with `text` generated by existing formatters.
2. Convert code tools first.
3. Convert facts tools.
4. Add `format: "json"` after all major tools are converted.

Do not change default text output in the same commit as schema expansion.

## 4. Phase 1 — Index freshness and snapshot correctness

**Status: done** (2026-11-30). Implemented in `freshness.py`, `codeindex.py`,
`search.py`, `mcp_server.py`, CLI and bridge; covered by `tests/test_freshness.py`.

### 4.1 Schema changes

In `semantic_memory/db.py`:

- Extend `file`:

```sql
ALTER TABLE file ADD COLUMN mtime_ns INTEGER;
ALTER TABLE file ADD COLUMN indexed_at TEXT;
```

- Add meta keys written by `codeindex.index_root()`:

```text
index_head
index_head_time
```

- Add additive migration logic in `db._migrate()`.
- Old rows with NULL metadata must be treated as unknown/stale-prone, not as errors.

### 4.2 Populate metadata during indexing

In `semantic_memory/codeindex.py`:

- `index_paths()` should record `mtime_ns` and `indexed_at` for every indexed file.
- If hash matches but mtime differs, update `mtime_ns` only. This avoids permanent stale flags when content is unchanged.
- `index_root()` should record git HEAD if available:

```python
git rev-parse HEAD
```

- If git is unavailable or the directory is not a repo, leave `index_head` unset. Do not fail indexing.

### 4.3 Freshness in retrieval results

Update these functions in `semantic_memory/search.py` to include freshness metadata:

- `search_symbols`
- `symbol_by_name`
- `symbol_body`
- `callers`
- `callees`
- `references`
- `file_map`

Use one stat/hash check per unique file per query, not per result row.

In `mcp_server.py`:

- `_fmt_symbol()` appends `[stale]` or `[snapshot: file changed]` when stale.
- `file_outline`, `callers`, `callees`, and `references` include a compact stale marker.
- JSON output later exposes the full freshness dict.

Text output should stay concise:

```text
semantic_memory/search.py:270-294  search_symbols [function] [stale]
    def search_symbols(con, query, k=8, ...)
```

### 4.4 Symbol miss diagnostics

Current behavior:

```text
Symbol 'pointer_path_for_link' not found. Try code_search.
```

New behavior should distinguish cases:

1. Exact/prefix match exists in DB: return it.
2. Similar indexed symbols exist: return nearest names with scores.
3. Likely unindexed source file exists: name the file and suggest reindexing.
4. Nothing found on disk or index: say so plainly.

Implementation:

- In `search.py`, add:

```python
def symbol_candidates(con, name, k=5):
    # exact, prefix, contains, bounded difflib.SequenceMatcher scores
```

- In `codeindex.py`, add:

```python
def live_name_candidates(root, name, limit=5):
    # bounded scan of unindexed files whose path/basename matches name tokens
```

- Add caps:

```text
SEMANTIC_MEMORY_MISS_SCAN_FILES = 2000
SEMANTIC_MEMORY_MISS_SCAN_BYTES = 200000
```

- Skip directories according to existing `SKIP_DIRS` / `ALLOW_DOT_DIRS`.

Example output:

```text
Symbol 'pointer_path_for_link' is not in the index.
Nearest indexed symbols:
  pointer_path_for (score 0.82) semantic_memory/paths.py:44
Likely unindexed file: dfm/src/pointer.rs
Reindex it with: index_rebuild(path="dfm/src/pointer.rs")
```

### 4.5 Verification

Tests to add:

- indexed file unchanged → no stale marker;
- file edited after indexing → stale marker;
- file deleted → stale/missing marker;
- symbol exists on disk but not index → miss message names file;
- nonexistent symbol → no false unindexed-file claim;
- old DB migrates without errors;
- git HEAD absent → indexing succeeds.

## 5. Phase 2 — Index location and worktree pollution

**Status: done** (2026-11-30). Implemented in `config.py`, `migrate.py`, CLI, `gc.py`,
`init.py`, `uninstall.sh`, README/CHANGELOG; covered by `tests/test_index_location.py`.
The legacy in-worktree fallback was dropped afterwards (2026-12-01): the index is
cache-only, `migrate.py` and `migrate-index` are gone — see the `Unreleased` entry in
CHANGELOG. The design below describes the shipped interim state.

### 5.1 Config changes

In `semantic_memory/config.py`, add:

```python
def xdg_cache_home():
    return os.environ.get("XDG_CACHE_HOME") or os.path.join(os.path.expanduser("~"), ".cache")

def index_dir(root):
    explicit = os.environ.get("SEMANTIC_MEMORY_INDEX_DIR")
    if explicit:
        return explicit
    key = sha256(os.path.abspath(root))[:16]
    return os.path.join(xdg_cache_home(), "semantic-memory", key)
```

Use the XDG cache, not the state directory: the index is disposable and can be
rebuilt or removed at any time without harming user data. Keep
`SEMANTIC_MEMORY_DB` as the highest-priority override.

Refactor `config.db_path()` to call `index_dir(root)` instead of reading the module-level `INDEX_DIR` constant. Keep `INDEX_DIR` as a deprecated alias for existing importers during the transition, but do not use it for new path resolution.

Legacy fallback:

- If `<root>/.indexes/<root-hash>.db` exists and the XDG cache DB does not, continue using the legacy path. Resolve this from `root`, not the process cwd: bridge callers may pass an explicit root.
- Print a one-time deprecation warning in CLI/stderr; do not pollute MCP stdout.

### 5.2 Migration command

Add CLI command:

```bash
semantic-memory migrate-index [--to-xdg | --to-legacy] [--force]
```

Here `--to-xdg` targets the XDG cache directory.

Behavior:

- Resolve legacy and XDG cache DB paths.
- Refuse to overwrite without `--force`.
- Checkpoint WAL before copying:

```python
PRAGMA wal_checkpoint(TRUNCATE)
```

- Require that no MCP server or CLI process holds the index open; a checkpoint alone does not stop a concurrent writer. Copy to the new location, verify the copy, then remove the old files. Refuse with a clear error if removal fails.
- Move `.db`, `-wal`, and `-shm` together when present.
- Print old and new paths.

### 5.3 Init/plugin behavior

In `init.py`:

- If legacy index directory is used and target repo does not ignore `.indexes/`, print:

```text
warning: semantic-memory is using a legacy in-worktree index at .indexes/
Run `semantic-memory migrate-index --to-xdg` or add .indexes/ to your ignore rules.
```

- Add optional flag:

```bash
--exclude-index
```

which appends `.indexes/` to `.git/info/exclude` only. Do not edit `.gitignore`.

### 5.4 Consumer checklist

Changing index path resolution touches every place that reads the old constant or hardcodes `.indexes/`:

- `config.db_path()` — use `index_dir(root)`;
- `semantic_memory/cli.py` (`gc`) and `semantic_memory/gc.py` — collect from the resolved directory;
- `init.py` (`index_state`) and plugin init output — report the resolved location;
- `uninstall.sh` — remove the entire `$XDG_CACHE_HOME/semantic-memory/` cache directory (all project indexes) unless `--keep-indexes`; keep the legacy `.indexes/` purge/orphan handling. Do not delete arbitrary `SEMANTIC_MEMORY_DB` or `SEMANTIC_MEMORY_INDEX_DIR` override paths.
- README and CHANGELOG — document the new default, the env override, and migration;
- `tests/test_semantic_memory.py::test_db_per_root_files` — it currently patches `config.INDEX_DIR`; switch it to `SEMANTIC_MEMORY_INDEX_DIR` or patch `config.index_dir`, and keep a small compatibility test for the alias.

### 5.5 Verification

Tests:

- with no env override, fresh project creates no `.indexes/` in cwd;
- with `XDG_CACHE_HOME`, DB is created under `XDG_CACHE_HOME/semantic-memory/<hash>/`;
- explicit `SEMANTIC_MEMORY_INDEX_DIR` still wins;
- legacy DB is detected and used with warning;
- migration moves DB and WAL/SHM safely;
- uninstall removes `$XDG_CACHE_HOME/semantic-memory/`; GC finds the new location.

## 6. Phase 3 — Token efficiency

**Status: done** (2026-12-01). Implemented in `config.py`, `search.py`,
`mcp_server.py` and the CLI; covered by `tests/test_token_efficiency.py`. MCP tool
count is 14 (13 + `batch`); `format:"json"` and the richer stats remain Phase 6.

### 6.1 Compact `symbol` by default

Current schema:

```json
{"name": "string", "body": "boolean"}
```

New schema:

```json
{
  "name": "string",
  "body": {"oneOf": [{"type": "boolean"}, {"type": "string", "enum": ["full"]}]},
  "maxLines": "integer",
  "lines": {"type": "array", "items": {"type": "integer"}, "minItems": 2, "maxItems": 2},
  "path": "string"
}
```

Behavior:

- Default: header + signature + doc only.
- `body: true` or `body: "full"`: include body for backward compatibility.
- `body: false`: no body.
- `maxLines`: cap returned body lines.
- `lines: [start, end]`: absolute file lines, clamped to the symbol's indexed range. When the file is stale, label the result `[snapshot]` and suggest `index_rebuild(path=...)` instead of presenting the lines as current.
- If both `lines` and `maxLines` are provided, `lines` selects the range and `maxLines` caps it.
- Multiple matches share one output budget, e.g. `SEMANTIC_MEMORY_SYMBOL_RESULT_MAX_LINES = 160`.

Add the new `path` filter using the escaped LIKE helper.

### 6.2 `code_search.compact`

Add:

```json
{"compact": "boolean"}
```

Default false preserves current behavior.

Compact output:

```text
semantic_memory/search.py:297-310  symbol_by_name [function] via=fts
```

Default remains header plus signature/doc line.

### 6.3 `batch` tool

Add tool:

```json
{
  "name": "batch",
  "inputSchema": {
    "type": "object",
    "properties": {
      "calls": {
        "type": "array",
        "items": {
          "type": "object",
          "properties": {
            "name": {"type": "string"},
            "arguments": {"type": "object"}
          },
          "required": ["name"]
        }
      },
      "maxResultChars": {"type": "integer"}
    },
    "required": ["calls"]
  }
}
```

Rules:

- Maximum subcalls: 8.
- Default `maxResultChars`: 20000.
- No nested `batch`.
- Each subcall catches its own error.
- Deduplicate identical calls.
- When used with `symbol`, default compact output applies.
- JSON format later returns an array of named results.

### 6.4 Verification

Tests:

- default `symbol` emits no body;
- `body: true` and `body: "full"` emit body;
- `maxLines` and `lines` clamp correctly;
- `symbol.path` filters correctly and escapes `_`;
- `code_search.compact` emits one line per hit;
- `batch` isolates errors, forbids recursion, and honors shared budget;
- update MCP tool count assertion from 13 to 16 after facts tools are also added.

## 7. Phase 4 — Cleaner call graph

**Status: done** (2026-12-01). Implemented in `codeparse.py` (`_call_target`,
`_attribute_chain`, `_rust_arm_body`, `_enum_variant_lines`), `db.py` (additive
`callee_qual`/`kind` columns), `codeindex.py` (`PARSER_GEN` stamp), `search.py`
(`_sym_by`, `_callee_target`, `callees`, `callers`) and the MCP/CLI renderers.
A bare callee is also matched by symbol name, so a method reached through a
receiver variable (`store.load(...)`) resolves to `Store.load` rather than the
call site; unresolved externals keep the call site.

### 7.1 Callees with file and line

Change `search.callees()` to return:

```python
[{"callee": "walk", "file": "semantic_memory/codeparse.py", "line": 173, "kind": "function"}]
```

MCP output:

```text
Calls:
  semantic_memory/codeparse.py:173  walk [function]
  semantic_memory/codeparse.py:202  visit [function]
```

Kind is best-effort from `sym.kind` when a matching symbol is known.

### 7.2 Better call extraction

Schema additions:

```sql
ALTER TABLE call ADD COLUMN callee_qual TEXT;
ALTER TABLE call ADD COLUMN kind TEXT;
```

Parser changes in `codeparse.py`:

- Python:
  - preserve receiver chains where statically known: `SyncWalk.handle_symlink`;
  - store both bare and qualified aliases;
  - skip calls in comments/docstrings (already true for Python AST calls).
- Generic languages:
  - strip comments and strings before regex call scan;
  - skip definition lines;
  - skip enum/type variant constructor lines when they are not calls;
  - add macro recognition for `name!(...)`;
  - reduce duplicate call rows from `_qualify_nested`.

Operational note:

- Old noisy call rows persist because unchanged files are skipped by hash.
- Bump a schema generation in `meta` when parser behavior changes.
- Detect the old generation and force reparse on next `index_rebuild`.

### 7.3 Qualified callee lookup

`callers` should match either:

```sql
c.callee = ? OR c.callee_qual = ?
```

So `callers("SyncWalk.handle_symlink")` finds both `SyncWalk.handle_symlink(...)` and locally resolved `handle_symlink(...)` where available.

### 7.4 Verification

Tests using synthetic Rust/Python fixtures:

- enum variants `Copy`, `Moved` are not calls;
- comment text `given(place)` is not a call;
- `SyncWalk.handle_symlink` resolves;
- callees include `file:line`;
- macro calls are recognized;
- forced reindex clears old noisy rows.

## 8. Phase 5 — Facts usability

**Status: done** (2026-12-02). Implemented in `facts.py` (`parse_entries` gained
`include_archive`, plus `topic_counts`, `list_facts`, `fact_ref` and a
`known_topics` fix), `mcp_server.py` (`topics_list`, `facts_list`, the shared
`_topic_hint` for `facts_search` and `facts_list` misses, the rewritten
`facts_add` description) and `cli.py` (`topics`, `facts --list`, `--archived`).
Topics stay runtime state: the static schema does not name any of them.

### 8.1 `topics_list`

Add MCP tool:

```json
{
  "name": "topics_list",
  "inputSchema": {
    "type": "object",
    "properties": {
      "counts": {"type": "boolean"}
    }
  }
}
```

Output text:

```text
Topics:
  flow (18 facts)
  plugin (9 facts)
  state (4 facts)
```

Implementation uses `facts.known_topics()` and `facts.parse_entries()`.

### 8.2 `facts_list`

Add MCP tool:

```json
{
  "name": "facts_list",
  "inputSchema": {
    "type": "object",
    "properties": {
      "topics": {"type": "array", "items": {"type": "string"}},
      "limit": {"type": "integer"},
      "includeArchive": {"type": "boolean"}
    }
  }
}
```

Behavior:

- Lists active bullets by default.
- Archive entries only with `includeArchive: true`.
- Superseded entries are included only if explicitly present in the requested file view; document this clearly.
- Default limit: 50.

### 8.3 Better empty `facts_search`

Replace:

```text
No facts match the query.
```

with:

```text
No facts match the query.
Known topics: flow, plugin, state.
Try facts_list(topics=["flow"]) or facts_add to record a new fact.
```

Respect `topic` and `excludeTopics` when choosing hints.

### 8.4 Better `facts_add` help

Update static tool description with conventions:

- one bullet = one fact;
- optional `(YYYY-MM-DD)` prefix is added automatically;
- topic becomes `memory/<topic>.md`;
- unknown topics are auto-created;
- duplicates are skipped unless `force: true`;
- secrets are best-effort redacted.

Do not try to inject current topics into the static MCP schema. Use `topics_list` and empty-search hints for runtime topic discovery.

### 8.5 Verification

Tests:

- `topics_list` reflects current `memory/*.md`;
- `facts_list(topics=[...])` filters correctly and omits archive by default;
- empty `facts_search` includes bounded topic hints;
- `facts_add` description contains conventions;
- CLI parity commands added: `semantic-memory topics` and `semantic-memory facts --list`.

## 9. Phase 6 — Structured output and richer stats

**Status: done** (2026-12-02). Read tools return their structured `ToolResult.data`
for `format: "json"`; `index_stats` reports the opened database path and sizes,
stored git head metadata, indexed timestamps, and mtime-based stale/missing counts.
MCP text stays byte-identical on a healthy index and appends only actionable
`freshness:` / `unindexed:` lines; JSON and the CLI carry the full record.

### 9.1 `format: "json"`

Add to tools once handlers return `ToolResult.data`:

```json
{"format": {"type": "string", "enum": ["text", "json"], "default": "text"}}
```

Start with:

- `code_search`
- `symbol`
- `callers`
- `callees`
- `references`
- `file_outline`
- `project_map`
- `facts_search`
- `facts_list`
- `topics_list`
- `index_stats`
- `batch`

JSON is returned as serialized JSON in the existing text content block for compatibility:

```json
{"content":[{"type":"text","text":"{\"...\": ...}"}]}
```

Later, if client support is verified, add MCP `structuredContent`.

### 9.2 Richer `index_stats`

Extend `search.stats()` and MCP/CLI output with:

```text
dbPath
dbBytes
walBytes
shmBytes
indexHead
indexHeadTime
oldestIndexedAt
newestIndexedAt
staleFiles
missingFiles
unindexedFiles
unindexedPaths
```

Add optional args:

```json
{
  "freshness": {"type": "boolean", "default": true},
  "deep": {"type": "boolean", "default": false}
}
```

Definitions:

- default `freshness: true` checks indexed files via stored mtime only;
- `deep: true` walks the tree to detect new/unindexed files and adds
  `unindexedFiles` plus sorted `unindexedPaths` (capped at 50);
- `freshness: false` returns null `staleFiles` / `missingFiles`; `deep: false`
  returns null unindexed fields, so "not checked" is never reported as zero;
- `indexHead` comes from stored meta, not a live git subprocess;
- index size includes `.db`, `-wal`, and `-shm` when present.

### 9.3 Verification

Tests:

- text output stays byte-identical on a healthy index and appends only actionable
  `freshness:` / `unindexed:` lines;
- JSON output parses and includes the full stats record;
- stats includes index size;
- stale file count changes after a content edit; an mtime-only touch is reported stale as a conservative false positive;
- `deep: true` reports unindexed files and paths;
- no git subprocess is required for normal stats.

## 10. Documentation and compatibility

### README

Update sections for:

- index storage and migration;
- freshness/stale markers;
- compact symbol/call output;
- new tools: `batch`, `facts_list`, `topics_list`;
- `format:"json"`;
- richer stats.

Keep the existing settings documentation focused; do not mix retrieval-recall discussion into settings docs.

### CHANGELOG

Add entries grouped by:

- correctness;
- storage;
- token efficiency;
- call graph;
- facts;
- output/stats.

### Tool count

MCP tool count changes from 13 to 16:

- add `batch`;
- add `facts_list`;
- add `topics_list`.

Update tests and README accordingly.

### Config/env additions

Document:

```text
SEMANTIC_MEMORY_MISS_SCAN_FILES
SEMANTIC_MEMORY_MISS_SCAN_BYTES
SEMANTIC_MEMORY_SYMBOL_RESULT_MAX_LINES
```

Existing env vars remain supported:

```text
SEMANTIC_MEMORY_DB
SEMANTIC_MEMORY_INDEX_DIR
SEMANTIC_MEMORY_MEMORY_DIR
```

## 11. Suggested commit sequence

1. **Freshness schema and helper**
   - DB columns, migration, freshness helper, indexing metadata.

2. **Freshness-aware output**
   - stale markers, snapshot labeling, symbol miss diagnostics.

3. **Index relocation**
   - XDG cache default, legacy fallback, migration command, init warning, uninstall cache cleanup.

4. **Compact symbol and path filter**
   - schema, formatter, docs, tests.

5. **Code_search compact and batch**
   - shared budget, error isolation, tests.

6. **Callee output and parser hardening**
   - file:line, call schema fields, forced reparse generation.

7. **Facts tools**
   - topics_list, facts_list, empty-search hints, CLI parity.

8. **Structured output foundation**
   - ToolResult refactor, format argument, JSON tests.

9. **Richer stats**
   - size/freshness/git-head fields.

10. **Docs/release pass**
    - README, CHANGELOG, tool count, migration notes.

## 12. Acceptance criteria

The feature work is complete when:

- an uncommitted edit causes affected symbol results to be marked stale or snapshot-based;
- a symbol miss can distinguish “not indexed” from “does not exist” and name likely files;
- a fresh project no longer creates `.indexes/` in the worktree by default;
- every `config.INDEX_DIR` consumer listed in §5.4 uses `index_dir(root)`, including tests, GC/uninstall and docs;
- legacy indexes can be migrated safely without racing a live writer;
- `symbol` no longer returns full bodies by default;
- `symbol` supports `body:"full"`, `lines`, `maxLines`, and `path`;
- `callees` includes `file:line`;
- enum variants/comments no longer appear as calls in synthetic regression tests;
- `facts_search` with no hits lists known topics;
- `batch`, `facts_list`, and `topics_list` are exposed and tested;
- `format:"json"` returns parseable output for major tools;
- `index_stats` reports index size and stale/missing file counts;
- all text-mode output remains backward compatible unless explicitly changed above.

## 13. Main risks and mitigations

| Risk | Mitigation |
|---|---|
| Freshness checks become expensive | mtime first, hash only when needed, one check per unique file per query. |
| Schema migrations break old DBs | additive columns, NULL-safe reads, migration tests with old fixture DBs. |
| XDG cache move breaks existing installs | legacy fallback and explicit migration command. |
| Migration races with a live index writer | require no active server/CLI, copy-and-verify before deleting old files. |
| LIKE escaper misses a query path | cover symbol names and facts topics too; test patterns with `_`/`%` in names as well as paths. |
| Parser changes leave stale call rows | bump parser generation in meta and force reparse. |
| Text/JSON formatters drift | single `ToolResult.data` source. |
| Path filters broaden due SQL wildcards | central LIKE escaper and tests with `_`/`%` in paths. |
| Tool count/schema changes break clients | keep text default, document new tools, update tests. |
| Miss diagnostics scan too much | bounded file/byte caps using config env vars. |
