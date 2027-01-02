# semantic-memory

Search memory for LLMs: project facts + code index, one hybrid engine,
MCP server for the harness. Version 0.2.0 — see the upgrade note under
"Automatic memory".

## What is here

- Project facts are read from `memory/*.md` in the project root (the single source
  of memory): one bullet = one decision, `##` = a section, the topic is the file name.
  New bullets are dated `- (YYYY-MM-DD) decision`; retired decisions go under
  `## Archive` (kept in git, not indexed or injected). Writes are deduplicated and
  secrets are redacted. Memory follows the process cwd; the per-root code index is
  disposable and lives in `$XDG_CACHE_HOME/semantic-memory/<hash>/`. Override with
  `SEMANTIC_MEMORY_MEMORY_DIR` / `SEMANTIC_MEMORY_INDEX_DIR` (or one shared
  `SEMANTIC_MEMORY_DB` for all roots).
- `semantic_memory/` — the package:
  - `facts.py` — facts by topic, the index is rebuilt only for changed topics;
  - `codeparse.py` — code parsing: Python through `ast`; other languages go
    through tree-sitter grammars when the optional `treesitter` extra is
    installed, otherwise definition line + body extent by braces;
  - `codeparse_ts.py` — optional tree-sitter parsing for non-Python languages
    (js/ts/tsx/go/rust/java/kotlin/c/cpp/rb/php); without the extra `parse`
    declines and `codeparse` falls back to its heuristics;
  - `codeindex.py` — walk of the root, symbols, calls, references, file summary;
    a file is rebuilt only when its sha256 changes. Changed or deleted files are
    marked stale in search results with an actionable `index_rebuild` hint;
    `index_rebuild` accepts a file or directory. Indexing writes in chunks
    (`config.EMBED_CHUNK`, 128 texts): each chunk embeds, writes its completed
    files and commits, so `cli index` reports progress (`N/M files` on stderr)
    and an interrupted run resumes by hash — committed files are skipped, at
    most one chunk of work is lost;
  - `search.py` — hybrid: SQLite FTS5 over tokens (including camelCase
    splitting; the fact table stems with porter, the symbol table stays
    exact-token) + embedding vectors (Qwen3-Embedding-0.6B by default),
    merged by rank; the vector branch runs
    only when exact tokens cannot fill the answer, and `fast` mode skips it
    entirely;
  - `mcp_server.py` — MCP server on stdio, 21 tools, no external dependencies;
  - `bridge.py` — NDJSON bridge for the plugin (`recall` / `add` / `reindex` /
    `decisions_for` / `lint` / `stats`);
  - `cli.py` — the same functionality from the command line;
  - `gc.py` — removes orphaned per-root index databases from the cache.
- `init.py` — venv, packages, model cache, index build, plugin delivery into the code root.
- `.opencode/plugins/semantic-memory/` — OpenCode V2 plugin: automatic capture of the
  dialogue and injection of recalled facts (see "Automatic memory").
- `tests/test_semantic_memory.py` — smoke tests for parsing, index, search and MCP.
- `tests/test_freshness.py` — stale snapshots, single-file rebuild and symbol misses.
- `tests/test_index_location.py` — XDG cache default, env overrides and GC.
- `tests/test_bridge.py` — smoke test for the NDJSON bridge.
- `tests/test_init_plugin.py` — smoke test for plugin delivery into a code root;
  the other `tests/test_*.py` cover retrieval quality, dedupe, fact lifecycle,
  path safety, call graph, tree-sitter parsing and index GC.
- `bench/` — offline retrieval gates (`test_quality.py`), the grep-equivalent
  task suite (`greptasks.py` + `test_greptasks.py`) and a reporting-only A/B
  session harness (`ab.py`).

## Why not just grep

The LLM reads code in fragments and loses the links: who calls a function, where its
definitions are, what a file does. Here, instead of fragments — the symbol in full
(`file:lines` + body), a call directory and a file map.

What the search actually is: tokenized full-text ranking over symbol names,
signatures, bodies and docstrings, with a vector re-rank on top. The vectors help —
on this repository, switching them off drops found@5 from 10/12 to 7/12 on literal
questions and from 4/5 to 2/5 on paraphrased ones — but most hits still carry exact
token support (`via=fts`), so treat it as ranked lexical search over code, not as
understanding. Vectors run only when exact tokens cannot fill the answer: an exact
query never pays for a scan, whatever the size of the index, and `fast` mode
answers from bm25 alone.

Measured head-to-head on this repo (34 files, 244 symbols):

| Question shape | semantic-memory | ripgrep |
|---|---|---|
| literal ("relevance floor") | answer in top 5: 10/12, ~0.7 KB per query | answer somewhere: 10/12, ~1.3 KB, at match 2-27 |
| paraphrased ("stop weak matches") | 4/5 | 0/5, no matches at all |
| memory ("how do I disable…") | 5/6, natural wording works | 1/6 with the question's words, 6/6 only with the exact term |
| `refs MIN_VECTOR_SIM` | 121 B | 1.3 KB |

Two limits come out of the same test: test and benchmark symbols crowd out
implementation files for literal questions (narrow with `--path semantic_memory/`),
and the symbol index skips dot-directories unless whitelisted (`.opencode`,
`.github` by default; `SEMANTIC_MEMORY_INDEX_DOT_DIRS` overrides) —
`text_search` with `includeHidden: true` (or `rg --hidden`) covers them.

The honest comparison:

| Tool | Persistent decisions | Call graph | One round trip | Large repos |
|---|---|---|---|---|
| `grep` / ripgrep | no | no | yes | excellent |
| LSP | no | yes | no (several requests) | good |
| Serena-like semantic tools | partial | partial | usually no | memory-heavy |
| semantic-memory | yes (`memory/*.md`) | yes (`callers`/`refs`) | yes (`index_stats` + recall) | exact vector scan, bounded streaming over the cache budget |

On the offline fixture (`python -m pytest bench/test_quality.py`) the measured gates
are code recall@5 **1.00**, MRR **0.97**, facts recall/precision@5 **1.00**
(MRR **0.93**), `decisions_for` recall/precision@5 **1.00**, nonsense queries **0** injected
facts and warm recall p95 **~7 ms**. Those numbers describe a
17-symbol fixture, not a production monorepo: vector search is an exact NumPy
scan (streamed in bounded chunks over the cache budget), and non-Python parsing
is grammar-based only with the optional `treesitter` extra.
Use grep — or `text_search` for exact identifiers, config strings and regexes inside
the project — for exact text; use this tool for "where/how does X work" when you do
not know the vocabulary, for the call graph, and for decisions that must survive
between sessions. LSP still wins on large repos.

## Install

```bash
pipx install .[embeddings]        # or: python -m pip install -e .[embeddings]
semantic-memory stats             # console script from pyproject.toml
python init.py --check            # plugin, bridge, index and memory state
```

The first embedding downloads the multilingual Qwen3-Embedding-0.6B model
(~2.3 GB) into `.models`. Extras: `embeddings` (fastembed), `treesitter` (grammar parsing for
js/ts/go/rust/java/kotlin/c/cpp/rb/php), `vec` (sqlite-vec, optional) and
`dev` (pytest, ruff). Without fastembed, search still works on exact tokens;
without `treesitter`, non-Python files fall back to heuristic parsing.

### GPU (optional)

With a discrete GPU, embeddings run on it automatically: fastembed's default
`cuda=Device.AUTO` picks `CUDAExecutionProvider` when the installed onnxruntime
is built with CUDA, and falls back to CPU with a warning otherwise — a GPU-less
machine sees no change. To enable, replace the CPU-only onnxruntime with the GPU
build (the two distributions conflict — they provide the same module):

```bash
pip uninstall -y onnxruntime
pip install "onnxruntime-gpu[cuda,cudnn]"   # CUDA wheels; NVIDIA driver 580+
```

`SEMANTIC_MEMORY_EMBED_DEVICE` overrides the choice: `auto` (default — fastembed
detection), `cpu` (force CPU), `cuda` (require the GPU — raises with the install
command instead of degrading silently, including fastembed's internal CPU
fallback), `ephemeral` (the model lives in RAM at rest; VRAM serves indexing
only — see below), `daemon` (one shared model process for all servers — see
below). `stats`/`index_stats` report the provider actually in use
(`provider: CUDAExecutionProvider`) and, in ephemeral mode, the window state
(`gpu: idle|loaded|degraded`). Vectors are device-independent up to fp
rounding: switching devices does not reset the index and does not change the
model stamp.

`SEMANTIC_MEMORY_EMBED_CUDA_DEVICE` says which card: the 0-based CUDA device
index (the order `nvidia-smi` lists devices in) that every CUDA session uses
— the `cuda` master, `auto`'s detected one and the ephemeral window's alike.
Unset keeps device 0; a box whose GPU 0 belongs to something else (a game
server, say) points this at the quiet card. `cpu`/`ephemeral` masters never
touch CUDA, so there the index only reaches the window.

`daemon` shares one model process across all servers: each MCP server is
its own OS process and an onnxruntime session has no cross-process
sharing, so N sessions used to mean N VRAM copies. In daemon mode every
embed() rides a single detached daemon (spawned lazily by the first
client, on the pinned card) over loopback TCP; client connections are
leases, and at zero leases the daemon exits at once — the MCP-like
lifecycle the owner chose: it dies with its last user, and the next
embed respawns it (~3–5 s with a warm model cache). The grace knob
`SEMANTIC_MEMORY_EMBED_DAEMON_IDLE_MINUTES` overrides: >0 delays the
exit by that many minutes, <0 = never. Exiting returns the VRAM.
P18 adds two hygiene rules on top (owner, 2027-01-02): the daemon also
exits `SEMANTIC_MEMORY_EMBED_DAEMON_IDLE_SECONDS` (default 20) seconds
after the last embedded request even with live leases — the card comes
back between work bursts — and only index-creation calls may spawn a
missing daemon: query-side searches pass `spawn=False` and fall back to
the text-only path while the daemon is down.
There is no in-process fallback: a daemon
that cannot start fails the embed (the existing text-only contract)
instead of building a RAM copy. `stats` reports the daemon state
(`daemon: pid N · device D · alive`).

`ephemeral` leaves the VRAM to everything else: the at-rest model is a CPU
master (~1.8 GB RAM for Qwen3-0.6B), and an indexing run copies it into VRAM
for the duration of its chunk loop, then drops the session (measured: the
driver reclaims weights and arenas within ~0.5 s — a separate process can
allocate the freed volume). Runs below `SEMANTIC_MEMORY_VRAM_MIN_TEXTS` texts
(default 32, the measured break-even where GPU throughput starts beating the
CPU master) never open the window; queries and facts always run on the
master. A window whose CUDA EP cannot load degrades to the CPU master for the
process lifetime (`gpu: degraded`).

Two runtime notes from measurement on an RTX 5070 Ti (Qwen3-Embedding-0.6B):
the CUDA provider DLL loads cuBLAS, so the bare `[cuda]` extra alone is not
enough — cuBLAS arrives with the `[cudnn]` extra. cuDNN itself turned out to be
optional for embedding-only (transformer, no convolutions) models: with
`[cuda]` + cuBLAS the provider loads, cpu/gpu vectors match at cos 1.000 and
warm query p95 is ~0.021 s (vs ~0.9 s on CPU). The `[cuda,cudnn]` command
above remains the documented, everything-included path.

## Uninstall

`uninstall.py` is the uninstaller (pure stdlib, Windows and Linux/macOS,
any Python 3.8+).

```bash
python uninstall.py                  # the plan, nothing changes
python uninstall.py --apply          # config entries, plugin copies, pip uninstall, all cached index DBs
python uninstall.py --apply --global # also ~/.config/opencode/opencode.json(c), which affects every project
python uninstall.py --apply --purge  # also .venv/, .models/ and memory/
python uninstall.py --apply --config other/opencode.jsonc --keep-plugin --no-kill
```

Dry run by default; every edited config file is copied to `<file>.uninstall-backup` first, so the edit
is reversible. Both the `opencode.json` and `opencode.jsonc` names are recognized at each target
location. Keep one component with `--keep-config`, `--keep-plugin`, `--keep-python`,
`--keep-indexes`, `--keep-models` or `--keep-memory`. `--no-kill` stops only the MCP server and the
bridge processes — the plugin restarts a killed bridge three times before giving up, so removing the
config entries is what keeps the service off. `memory/` is deleted only with `--remove-memory` or
`--purge`, into a tar archive first unless `--no-backup`: `memory/*.md` holds the decisions distilled
from past sessions and cannot be recovered afterwards. `--apply` removes the whole
`$XDG_CACHE_HOME/semantic-memory/` cache unless `--keep-indexes`.

On Windows run it with the venv python: `.venv\Scripts\python.exe uninstall.py`. Process lookup
uses `ps` on Linux/macOS and the native API on Windows (Toolhelp32 snapshot plus the command line
read from each process's PEB via `ctypes` — no PowerShell, no external dependencies); the memory
backup is a Python `tarfile` archive, so no `tar` or bash is needed anywhere. One Windows caveat:
`--purge` run from inside the venv skips deleting `.venv/`, because Windows locks the running
interpreter and a half-deleted tree would be left behind — rerun with the system Python to remove
the venv as well.

To remove only the automatic-memory plugin when it is attached globally, drop the whole `plugins`
entry from `~/.config/opencode/opencode.jsonc` and delete the entire
`.opencode/plugins/semantic-memory/` directory. OpenCode also auto-discovers that directory in
this project, so removing only the config entry leaves the plugin active, and deleting only
`index.ts` (the entrypoint named by `package.json`) leaves a broken plugin. Restart with
`opencode service restart`; `opencode plugin list` should no longer show `semantic-memory`.
The MCP server is configured separately and stays available until its `mcp.servers` entry is
removed.

## Running

It builds the same way on Windows and Linux; only the path to python in the venv
differs (`.venv\Scripts\python.exe` and `.venv/bin/python`).

Windows (PowerShell):

```powershell
python init.py                 # venv + packages + index (cwd)
python init.py --check         # state without any changes
python init.py --plugin        # copy the plugin into the code root, ping the bridge
python init.py --print         # the opencode.jsonc block for the code root
.venv\Scripts\python.exe -X utf8 -m semantic_memory.cli code "hybrid search" -k 6
```

Linux (bash):

```bash
python3 init.py                # venv + packages + index (cwd)
python3 init.py --check
python3 init.py --plugin       # copy the plugin into the code root, ping the bridge
python3 init.py --print        # the opencode.jsonc block for the code root
.venv/bin/python -m semantic_memory.cli code "hybrid search" -k 6
```

CLI (the same commands on both systems, from the semantic-memory folder; the code
root is the cwd, overridden with `--root`):

```bash
.venv/bin/python -m semantic_memory.cli index
.venv/bin/python -m semantic_memory.cli symbol Store.load
.venv/bin/python -m semantic_memory.cli callers build_index
.venv/bin/python -m semantic_memory.cli callees index_root
.venv/bin/python -m semantic_memory.cli facts "cooling fan" --topic node
.venv/bin/python -m semantic_memory.cli add "PSU: 550 W, 80+" --topic node
.venv/bin/python -m semantic_memory.cli facts "cooling fan" --min-sim 0.5 --exclude-topic chat
.venv/bin/python -m semantic_memory.cli topics
.venv/bin/python -m semantic_memory.cli facts --list [--topic node] [-k 50] [--archived]
.venv/bin/python -m semantic_memory.cli lint [--apply]
.venv/bin/python -m semantic_memory.cli gc [--days 90] [--dry-run]
.venv/bin/python -m semantic_memory.cli stats
```

`-k` and `--k` are both accepted, before or after the positional argument. The
`facts`, `lint` and `stats` commands refresh the fact index from `memory/*.md`
automatically; `gc` deletes index databases whose project root no longer exists
(or that are older than `--days`) from `$XDG_CACHE_HOME/semantic-memory/`, never
the current root.

On Windows use `.venv\Scripts\python.exe` instead of `.venv/bin/python`, and
`$env:VAR = …` instead of `export VAR=…`. Tests:
`python -m unittest discover -s tests -p "test_*.py"` and
`python -m pytest bench/test_quality.py`.

## Facts and memory hygiene

```md
# flow

## Decision stream

- (2026-11-23) The code root is the process cwd.
- (2026-11-24, superseded 2026-11-25) Old decision, kept for history.

## Archive

- (2025-01-01) Retired decision: visible in git, not indexed or injected.
```

- One bullet is one decision. Undated bullets still work and are backfilled from
  the file mtime on the next rebuild.
- Vector-only fact hits below `MIN_VECTOR_SIM` (default 0.45, env
  `SEMANTIC_MEMORY_MIN_SIM`) are dropped before rank fusion. A vector-only hit
  with no shared query token must reach `MIN_VECTOR_STRONG_SIM` (default 0.70,
  env `SEMANTIC_MEMORY_STRONG_SIM`): nonsense queries must inject nothing.
- Fact writes deduplicate bullets above `DEDUPE_SIM` cosine (default 0.92, env
  `SEMANTIC_MEMORY_DEDUPE_SIM`) or with identical normalized text.
- `memory_lint` / `cli lint` reports duplicates, near-duplicates, undated and
  stale facts (older than `STALE_DAYS`, default 180, env
  `SEMANTIC_MEMORY_STALE_DAYS`). `apply=true` removes only exact duplicates;
  near-duplicates are left for a human.
- Archived and superseded bullets stay in the file as history and are never
  indexed, so they cannot surface in a search. `topics_list` / `cli topics` name
  topics with their active counts; `facts_list` / `cli facts --list` reads a topic
  in file order and hides history unless `includeArchive` / `--archived`.
- Secrets (`api_key=…`, `sk-…`, `ghp_…`, `AKIA…`, `Bearer …`, long hex) are masked
  before a bullet is written to `memory/*.md`.

## Cross-platform

- Paths in the index are stored relative and with `/` (`codeindex.rel`), queries like
  `semantic_memory/search.py` work on both systems; `~` is expanded in
  `--root` and `SEMANTIC_MEMORY_ROOT`.
- SQLite, `ast`, regex parsing and `fastembed` (ONNX) exist on Windows and Linux; the
  model cache lives in `.models` (env `SEMANTIC_MEMORY_MODEL_CACHE`, default
  `<repo>/.models`) and is downloaded on the first run if there is no donor. Set
  `SEMANTIC_MEMORY_MODEL` to use a different embedding model (default
  `Qwen/Qwen3-Embedding-0.6B`). Switching the model changes vector
  semantics and dimension — the index database is stamped with the model
  name and reset on mismatch, so two models' vectors never share a table.
- Output is UTF-8: on Windows the CLI reconfigures stdout, on Linux the default encoding.
- `.gitattributes` pins LF for text files so a checkout on Windows does not rewrite
  line endings.
- Verified on Windows and Linux (tests + MCP over stdio).

## MCP for the harness

Server: `python /path/to/semantic-memory/run_mcp.py` — can be started from any
directory; or `python -m semantic_memory.mcp` from the semantic-memory folder (the same
`mcp_server.serve()` as in `semantic_memory.cli serve`). The code root is the working
directory of the process (the harness session cwd). The first tool call builds the
index for the current root under `$XDG_CACHE_HOME/semantic-memory/<hash>/`: each
project keeps its own index, switching directories does not touch other ones, and
unchanged files are skipped by sha256. `SEMANTIC_MEMORY_INDEX_DIR` overrides the
directory and `SEMANTIC_MEMORY_DB` sets one shared file for all roots (then a new
root clears the index of the old one). Facts are read from `memory/*.md` in the
root of each project — the source is single.

### OpenCode

V2 reads servers under `mcp.servers` (not `mcpServers`), a local server is
`"type": "local"` with `command` as one array. In the global config
`~/.config/opencode/opencode.jsonc`:

```jsonc
{
  "mcp": {
    "servers": {
      "semantic-memory": {
        "type": "local",
        "command": ["/path/to/semantic-memory/.venv/bin/python",
                    "/path/to/semantic-memory/run_mcp.py"]
      }
    }
  }
}
```

On Windows the same block, only the paths: `.venv\\Scripts\\python.exe` and `run_mcp.py`.
The python in `command` must be one that can import `semantic_memory`: the repository
venv `init.py` builds (the Running section), or any interpreter the package was
installed into (e.g. pipx's). The same block is written by the CLI:

```bash
opencode mcp add semantic-memory --global -- \
  /path/to/semantic-memory/.venv/bin/python \
  /path/to/semantic-memory/run_mcp.py
```

Do not set `cwd`: OpenCode starts the server in the working directory of the opened
project — that is exactly the directory being indexed. Do not set `pool: true` either:
it makes one connection for all directories and breaks the index by cwd.

Check: `/mcps` in the TUI or `opencode mcp list` — `✓ semantic-memory connected`.
The tools are visible in Code Mode as `tools.semantic-memory.*`.

### Automatic memory (OpenCode plugin)

OpenCode loads `.opencode/plugins/semantic-memory/` itself (plugins under
`.opencode/plugins/` are picked up automatically, no config edit needed). The plugin
does not touch the MCP tools — it adds injection and optional capture:

- `prompt` hook — recalled facts for the turn (echo of the same text filtered).
  Raw prompt capture is **off** by default.
- `context` hook — the `<memory>` block is added to system on every turn of the agent
  loop (including continuation); the message history is not modified.
- `session.execution.succeeded` — end of a turn: LLM distillation into facts is
  **off** by default because it resends the session context without `options.model`.
- `compaction` hook — state extraction is likewise opt-in via `distill: true`.
- `tool.execute.after` — after `edit` / `write` / `patch` (or the older
  `apply_patch`) calls reindex, so the
  code index stays fresh inside the turn; then (unless `driftAlerts: false`) asks the
  bridge which recorded decisions govern the edited files and, when any do, queues a
  bounded `<drift-alert>` nudge for the next `context` hook — at most 3 files × 3
  decisions, deduped per window, one-shot, never a block.

**Upgrade note (0.2.0):** `captureChat` and `distill` now default to `false` (they
were `true`). Set both to `true` explicitly to restore the old behavior. `inject`
stays on, but recall is filtered with `excludeTopics: ["chat", "state"]` and a
similarity floor, so raw prompts are never injected by default.

The bridge is a separate process `python -m semantic_memory.bridge` on NDJSON (one
request line → one answer line with the same `id`): embeddings, FTS and the incremental
index stay in Python, the plugin only sends commands. It no longer hashes the code
tree on `recall`/`add`/`stats`; only `reindex` scans. The bridge opens the same database
as the MCP server; `journal_mode=WAL` and `busy_timeout` let them work in parallel. A
topic keeps at most `config.MAX_TOPIC_BULLETS` bullets; older ones move under
`## Archive` instead of being deleted.
One server runs sessions from several projects at once, so the project directory is
resolved per event (`event.location` → `session.get`) and each directory gets its own
bridge: `memory/*.md` and the project's own index always belong to the session's own
project, never to the directory that loaded the plugin. When the server reports no
directory, memory is skipped instead of guessed. Requests during a bridge restart are
queued (bounded at 64); after three failed restarts memory stays disabled and logs once
to stderr. Idle bridges are stopped after `SEMANTIC_MEMORY_IDLE_MS` (default 10 minutes)
and at most 32 are kept.
These bridge limits are internal `createRegistry` settings (`queueSize` 64, `sweepMs`
60 s, `maxBridges` 32, `restartDelays` 1/5/15 s); only the timeout and idle age are
env-overridable, and none are exposed as plugin options.
Python for the bridge: option
`python` → `SEMANTIC_MEMORY_PYTHON` → `.venv/bin/python` (`.venv\Scripts\python.exe` on
Windows) → `python3`.

Options are only applied when the plugin is attached explicitly (auto-discovery uses
the defaults):

```jsonc
{
  "plugins": [
    {
      "package": "./.opencode/plugins/semantic-memory",
      "options": {
        "python": "/path/to/semantic-memory/.venv/bin/python",
        "model": { "providerID": "localapi", "id": "gyro-gyro-s" },
        "distill": false,
        "inject": true,
        "captureChat": false,
        "excludeTopics": ["chat", "state"],
        "minSim": 0.45,
        "debug": false,
        "logFile": "/tmp/semantic-memory.log",
        "recallK": 5,
        "chatTopic": "chat",
        "stateTopic": "state",
        "reindexTools": ["edit", "write", "apply_patch", "patch"],
        "driftAlerts": true,
        "driftDedup": "turn"
      }
    }
  ]
}
```

`model` is the model for fact extraction (`ctx.experimental.generate.text`); without it
extraction runs as a transit request `ctx.session.generate` on the session model — the
reason distill is opt-in. `captureChat: true` writes user turns (redacted) into
`memory/chat.md`; `distill: true` also extracts decisions. `debug: true` (or
`SEMANTIC_MEMORY_DEBUG=1`) writes recall/inject/distill/redaction counts to stderr —
together with `opencode run --print-logs` you see `[semantic-memory] inject → system: N`.
A server that already runs keeps the plugin's stderr out of the CLI's output, so
`logFile` appends the same lines to a file (a debug aid; never required).
`SEMANTIC_MEMORY_TIMEOUT_MS` (default 10 000; reindex keeps at least 30 000) bounds a
request so a dead bridge never hangs a hook.
`recallK` (default 5, clamped to 1–10) caps the facts recalled for one user prompt.
`chatTopic` (default `chat`) and `stateTopic` (default `state`) name the topics
written by capture and compaction distillation; names must match the topic regex.
`reindexTools` (default `edit`, `write`, `apply_patch`, `patch`) lists the tools whose
completion triggers a code reindex. `driftAlerts` (default `true`) enables the
drift nudge: after a write-tool call, the edited paths go to one batch
`decisions_for` query and the governed decisions ride into the next context as a
`<drift-alert>` block. `driftDedup` (default `"turn"`; `"session"`, `"turn"` or
`"edit"`, unknown values fall back to `"turn"`) picks the dedup window: the same
file+decision nudges at most once per turn, per session, or — with `"edit"` — on
every edit call.

**Privacy:** with the defaults, the plugin writes nothing: recall is read-only and
`memory/*.md` is the project's source-of-truth file. Track it if you want decisions
committed. Enable capture/distill only for decisions you want in the repository.
Secrets are redacted both in the plugin (before the distill prompt and chat bullet)
and in Python (before the bullet is written). Disable the whole layer by removing
the plugin and the MCP server from the config.

### Installing into another project

OpenCode auto-discovers `.opencode/plugins/` only in the directory it opens, so in someone
else's project the plugin must be copied there and told which python has semantic-memory.
Run this from the semantic-memory folder with the project as the code root (cwd, or
`SEMANTIC_MEMORY_ROOT=/path/to/project`):

```bash
python init.py --plugin        # copy the plugin into the code root, then ping the bridge
python init.py --check --print # state of the code root + the ready opencode.jsonc block
```

`--plugin` copies `.opencode/plugins/semantic-memory` into
`<code root>/.opencode/plugins/semantic-memory` and is idempotent by sha256: files identical
to the repository are not copied, files edited by the user are skipped unless `--force`.
Then it starts `python -m semantic_memory.bridge` in the code root once and prints
`bridge: alive (<root>)` — the same command OpenCode will run. With `--print` added, the
config block is printed after the ping.

`--print` prints the block to merge into the project's `opencode.jsonc` (or the global config):

```jsonc
{
  "mcp": {
    "servers": {
      "semantic-memory": {
        "type": "local",
        "command": ["/path/to/semantic-memory/.venv/bin/python",
                    "/path/to/semantic-memory/run_mcp.py"]
      }
    }
  },
  "plugins": [
    {
      "package": "/path/to/project/.opencode/plugins/semantic-memory",
      "options": {"python": "/path/to/semantic-memory/.venv/bin/python"}
    }
  ]
}
```

The `python` option is the venv of this repository. The plugin derives the repository path
from it (`<root>/.venv/bin/python` → `<root>`) and gives it to the bridge as `PYTHONPATH`,
so the package is found even when the project lives elsewhere; on Windows the same is
`.venv\Scripts\python.exe`. Without `python` the plugin falls back to the project's own
`.venv`, and the bridge dies with `ModuleNotFoundError`.

### Other harnesses

`mcpServers` format, stdio. Do not set `cwd` — the harness starts the server in the
session's working directory, and that is the directory we index:

```json
{
  "mcpServers": {
    "semantic-memory": {
      "command": "C:\\Users\\user\\semantic-memory\\.venv\\Scripts\\python.exe",
      "args": ["C:\\Users\\user\\semantic-memory\\run_mcp.py"]
    }
  }
}
```

Linux — the same block, only the paths:

```json
{
  "mcpServers": {
    "semantic-memory": {
      "command": "/path/to/workspace/semantic-memory/.venv/bin/python",
      "args": ["/path/to/workspace/semantic-memory/run_mcp.py"]
    }
  }
}
```

Check without a harness — requests over stdin:

```powershell
Get-Content tests/mcp_requests.jsonl | .venv\Scripts\python.exe -m semantic_memory.mcp
```

```bash
cat tests/mcp_requests.jsonl | .venv/bin/python -m semantic_memory.mcp
```

Tools (21): `code_search`, `text_search`, `batch`, `recall`, `decisions_for`,
`review_brief`, `symbol`, `callers`, `callees`, `references`, `file_outline`, `file_read`,
`project_map`, `topics_list`, `facts_list`, `facts_search`, `facts_add`,
`memory_lint`, `index_rebuild`, `index_stats`, `code_dupes`. Read tools
also accept `format: "json"`, which returns the structured data the text is rendered
from; write tools stay text-only.
`text_search` is the grep-shaped tool: literal (default) or regex search over live
files with `file:line` output and `contextLines`, scoped by `path`/`glob`, capped at
`maxMatches` (100) and a 32 KB output budget, skipping files over `maxBytes`
(1 MB), binary files and `.gitignore`'d paths; hidden files and dot-directories
need `includeHidden: true`. It never touches the index, so it works on a fresh
checkout before anything is indexed.
Each description states its own boundary: `code_search` and `references` send
exact literals, regexes and arbitrary text to `text_search`, `file_outline` and
`project_map` cover indexed files only, `index_stats` is the freshness
check to run before trusting symbol results, `decisions_for` sends
general fact search to `facts_search`, and `review_brief` sends file
contents to `file_read` and behavior search to `code_search`.
**Index coverage.** The symbol index walks the project root and indexes source
files by extension (python, javascript, typescript, go, rust, java, csharp,
c/cpp, ruby, php, markdown), skipping `SKIP_DIRS` (`.git`, `node_modules`,
`venv`, `dist`, `memory`, …) and dot-directories except `.opencode` and
`.github`. Coverage is configurable with comma-separated environment
variables: `SEMANTIC_MEMORY_INDEX_INCLUDE` / `SEMANTIC_MEMORY_INDEX_EXCLUDE`
take globs with the same syntax as `text_search`'s `glob` (exclude wins over
include), `SEMANTIC_MEMORY_INDEX_DOT_DIRS` replaces the whitelisted hidden
directories (an empty value indexes none) and `SEMANTIC_MEMORY_INDEX_EXT`
adds extensions as `.ext=language` pairs. Re-indexing drops files that are
no longer covered, and `index_stats` (MCP and CLI) prints the active globs
when they are not the default. Everything the index does not cover — configs,
yaml, hidden files — belongs to `text_search`.

Markdown is indexed as **sections** (P8): every ATX heading outside a fenced
code block becomes one symbol (`kind: section`) — heading to the next
same-or-higher heading (EOF when none), fence state tracked line by line.
Setext headings and frontmatter are out; `memory/*.md` stays in `SKIP_DIRS`
(the facts layer owns those files). Search semantics are the usual hybrid:
exact heading/body tokens via FTS (`п192`, identifiers quoted in prose),
meaning via the vector branch (Qwen3 is multilingual — a Russian question
against Russian sections). Markdown has no call graph, so `callers`,
`callees` and `references` never see sections. The size cap is per
extension: code stays at 220 KB (`MAX_FILE_BYTES`), markdown gets
`MD_MAX_FILE_BYTES` (2 MB, env `SEMANTIC_MEMORY_MD_MAX_FILE_BYTES`) because
a decision registry is legitimately large prose.
**Exact keys bootstrap in two steps.** Module-level constants
(`SEMANTIC_MEMORY_VEC_STREAM_ROWS = ...`) are assignments, not symbols: the
symbol index covers functions, classes and methods, so a `code_search` for an
exact key returns the related mechanisms but never the key's name or location.
Memory supplies the name (`recall`/`facts_search`), `text_search` pins its
location — and a `code_search` whose query carries an ALL_CAPS token that none
of the hits contains ends with a bounded pointer:
`exact keys/identifiers live outside the symbol index — use text_search` (the
JSON view carries the same pointer as `hint`). Queries without such a token,
and queries whose hits carry it, are unchanged.
Stale results are actionable, never silent: `code_search`, `symbol`, `callers`,
`references`, `file_outline` and `project_map` append one line per stale file —
`stale: file changed since index; call index_rebuild(path="...")` — and the JSON
carries the same hint as a structured `stale` list (`path`, `action`, `reason`),
so the next step is always explicit. A stale file refreshes with
`index_rebuild(path=...)` without restarting the server.
Refreshes are session-scoped: every fresh server process refreshes the index
when it starts, so edits made while the server was down are already in place
before the first query. Staleness only arises inside a long-lived session,
where files change after indexing — the normal MCP deployment shape — and
`index_rebuild(path=...)` is the in-session refresh that needs no restart.
`index_rebuild` is async (P11): the call returns immediately, the run
happens in a background thread, and progress lands in the database as
`meta.index_progress` after every chunk commit, so any process can read it
through WAL. `index_stats` (and `semantic-memory stats`) show `indexing`
(done/total files, mode, pid, elapsed seconds) while a run is in flight and
`indexError` when the last background run failed. A second `index_rebuild`
while a live run exists is refused with that run's progress; a progress key
with a dead pid means an interrupted run — the next call clears it and
resumes over the committed chunks (hash-skip, P9). Searches also carry an
index-level staleness note when the index drifted as a whole
(`code_search`/`recall`: `index: N stale files — consider index_rebuild()`);
they never error on staleness.
`code_search` accepts `lang`,
`path`, `minSim`, `useEmbed`, `fast` and `compact` (one line per hit), plus optional
`previewLines` (1-12) and `previewTopN` (1-3): the first source lines of the top
hits are attached to the answer, so "how is this implemented?" is often one call.
Stale files preview the indexed snapshot, `compact` suppresses previews, and the
default answer stays compact (no preview).
Scoping: `scope` is `all` (default), `source` or `tests` — test/bench/fixture
paths (`tests/`, `test_*.py`, `*.spec.ts`, `conftest.py`, …) are deprioritized
in the default ranking but stay visible; `scope: "tests"` searches only them,
`scope: "source"` excludes them. `glob`/`excludeGlob` filter root-relative paths
with the same syntax as `text_search` (`*` stays inside a directory, `**`
crosses, `*.py` matches at any depth). `dedupe` (default true) collapses hits
sharing a symbol name to the best one, so an implementation outranks a
same-named test helper; `dedupe: false` keeps every match. `symbol` returns
only a header, signature and doc by default; `body: true` (or `body: "full"`)
adds the indexed body, `maxLines` caps it, and `lines: [start, end]` selects
absolute file lines clamped to the symbol — stale files show `[snapshot]` and a
reindex hint instead of current lines. `path` filters symbols literally.
`batch` groups up to 8 calls with per-call error isolation, deduplication and a
shared `maxResultChars` (default 20000). `callees` lists each call target with
its definition site (`file:line  name [kind]`), so "what does this call" resolves
to code the LLM can open; an external target keeps its call site instead.
`self.m` / `this.m` / `cls.m` are stored under the owning class, so
`callers("Store.load")` also finds calls made through `self`, and a bare callee
is matched by symbol name too (`store.load(...)` → `Store.load`). All symbol
bodies in one call
share `SEMANTIC_MEMORY_SYMBOL_RESULT_MAX_LINES` (default 160); misses scan at
most `SEMANTIC_MEMORY_MISS_SCAN_FILES` (2000) files and
`SEMANTIC_MEMORY_MISS_SCAN_BYTES` (200000) bytes each. `facts_search` accepts
`excludeTopics`, `minSim` and `useEmbed`, and both it and `code_search` report
`via` (`fts`, `vec`, `both`) so recall quality is debuggable. `useEmbed: false`
drops the vector branch and searches exact tokens only, like `--no-embed` in the
CLI. The default path is adaptive: when exact tokens already fill the answer
(counted as distinct symbol names, since `dedupe` keeps one hit per name) the
query is not embedded and no vector scan runs, so an exact query costs the same
on a large index as on a small one; paraphrases still get the hybrid treatment.
`fast: true` (CLI `--fast`) goes further: bm25 ranking only, no vectors and no
model inference at all. `minSim` is the vector-only floor (default `0.45`, env
`SEMANTIC_MEMORY_MIN_SIM`): hits below it are dropped before fusion, while
exact-token hits always survive, so raising it filters the vector branch only.
`index_stats` reports embedding coverage as integers (`N/N symbols with a
vector`), the opened database path and `.db`/`-wal`/`-shm` sizes, stored git head
and indexed timestamps, and — with the default `freshness: true` — stale/missing
indexed file counts based on mtime alone. `deep: true` walks the tree and adds
unindexed files plus sorted paths (capped at 50); `freshness: false` skips the
stat calls. The JSON view carries the full record; text stays compact and appends
`freshness:` / `unindexed:` only when something is actionable. The CLI prints the
full record with `semantic-memory stats [--deep] [--no-freshness]`.
`code_search`'s `path`, `file_read` and `index_rebuild` reject paths
that escape the project root. Filters match literal substrings — `_`, `%` and
`\` are escaped as SQL LIKE wildcards, so `--path semantic_memory/` cannot reach
`semanticXmemory/`.
The memory surface is readable without relevance ranking: `topics_list` names the
topics currently in `memory/*.md` with a count of their active facts (topics are
runtime state, so the static schema never promises any of them), and `facts_list`
reads a topic in file order. Archived and superseded bullets are kept as history
and are not indexed, so both hide them by default; `includeArchive` (CLI
`--archived`) shows them tagged `[archived]` or `[superseded <date>]`, numbered
`#topic:archiveN` so ids of searchable bullets stay stable. A `facts_search` miss
answers with the topics that exist and the call to try next instead of "No facts
match the query."
Fact queries stem on the fact side: `fact_fts` carries SQLite's porter
tokenizer, so prose morphology matches ("floors" hits a fact about the
"floor"), while `sym_fts` stays exact-token `unicode61` — code identifiers
are fragment-split, and stemming them would merge distinct tokens with no
documented benefit. A compound fact query ("Who calls X, and why Y?") splits
on explicit markers (", and " / " and " / "; " / ", ") into at most three
subqueries — only when every clause carries ≥2 content tokens after stopword
filtering, so OOV questions never split — and the per-subquery rankings
interleave round-robin within the caller's `k`, so each half gets a slot;
single-clause queries take the untouched single-ranking path.
`recall` answers "where is it and why did we decide this?" in one round trip:
facts and code symbols are searched with the same query and returned as separate
sections (`Facts:` / `Code:`; JSON keys `facts` / `code`), each with its own
provenance — a fact never enters the code ranking, and no symbol stands in for a
decision. A fact bullet that names an indexed file or a `Class.method` carries
`links` into the index (exact path first, then a unique basename suffix; quals
match case-insensitively; ambiguous or unresolvable tokens link to nothing), and
`topic`/`excludeTopics` scope the facts side only. CLI:
`semantic-memory recall "query"`.
`decisions_for` inverts those links: "which decisions govern this file or
symbol?" is the compliance query behind behavioral sanity checks — a fact
governs via a resolved link or by naming the path/qual (case-insensitively),
ambiguous or dead tokens govern nothing, and superseded/archived bullets never
govern. Resolution stays query-time, so links follow file moves; each hit
carries `via` (`link`/`mention`) and `total` reports what `k` dropped. An
ungoverned file is a real answer with miss guidance, not an error.
`review_brief` is the reviewer's checklist in one call: pass the files you
touched (from git — diff parsing is out of scope) and each file comes back
with its symbols and signatures, their callers split tests vs source, the
recorded decisions governing it (`decisions_for`'s path route), and index
freshness with the `index_rebuild` step when stale. Bounded to 10 paths per
call, with compact per-file sections.
Practical split: `text_search` for exact identifiers, config strings and regexes in
live files; grep outside the project root;
`code_search` for "where/how does X work" without the code's vocabulary;
`callers`/`callees`/`refs` for the graph; `recall` for memory and code in one
call; `decisions_for` for what governs a file or symbol; `review_brief` for
the per-file review checklist; `facts_search` for
memory alone, and `topics_list`/`facts_list` to read memory as it is written.

## Measurement and limits

Offline gates: `python -m pytest bench/test_quality.py`. The fixtures and expected
answers live in `bench/fixtures/` and `bench/queries.json`; the gate thresholds are
code recall@5 ≥ 0.85 / MRR ≥ 0.6, facts precision@5 ≥ 0.80,
`decisions_for` recall/precision@5 ≥ 0.80, zero facts for nonsense
queries, chat excluded and warm recall p95 < 200 ms. The grep-equivalent suite:
`python bench/greptasks.py` reports `text_search` and ripgrep/GNU grep on the same
10 tasks (exact string, regex, config keys, YAML/JSON/TOML, markdown, hidden
directory, large fixture, crowded name) plus stale-index and crowding groups,
measuring recall@k, MRR, tokens, latency, false positives and whether the first
call already carries the evidence; `python -m pytest bench/test_greptasks.py` turns
that into a CI gate. `python bench/ab.py --model …`
runs the reporting-only A/B harness when the `opencode` CLI is installed; results go
to `bench/results/<date>.md`. CI runs unit tests and the offline gates on Linux and
Windows with Python 3.10/3.12, plus `ruff check` and the plugin helper tests.

Known limits:

- Without the `treesitter` extra, parsing of non-Python files is approximate:
  the definition line and the extent by braces. With it, symbols, calls and
  references come from real grammars (Kotlin is best-effort; C# has no binding
  and keeps the heuristics).
- Vectors need `fastembed` and the ONNX cache in `.models` (not in git); without them
  search works on text only.
- Embeddings are recomputed for changed files; deleted files are dropped from the
  index automatically.
- Files larger than `config.MAX_FILE_BYTES` and directories from `config.SKIP_DIRS`
  are not indexed.
- `text_search` walks live files on every call — bounded by `maxMatches`, `maxBytes`
  and a 32 KB output cap, and it honors `.gitignore` and `config.SKIP_DIRS`, but on
  very large trees the walk itself still costs.
- Vector search is an exact NumPy scan; above `ANN_WARN` (50 000) symbols
  `index_stats` prints a warning naming the scan shape. The optional `vec` extra
  (`sqlite-vec`) is reserved for a future ANN backend; the exact scan always works.
- Vector tables have an explicit memory policy: within `VEC_CACHE_FLOATS`
  (`SEMANTIC_MEMORY_VEC_CACHE_FLOATS`, default ~80 MB of float32) a table is
  stacked once per index generation and kept in an LRU cache of at most
  `VEC_CACHE_CAP` (`SEMANTIC_MEMORY_VEC_CACHE_ENTRIES`) filter variants, so a
  long-running MCP server does not re-read the BLOBs on every query (on a
  284-symbol project: 4 ms per query cached, 8 ms without the cache). Over
  budget it is never stacked: the scan streams the table in
  `VEC_STREAM_ROWS` (`SEMANTIC_MEMORY_VEC_STREAM_ROWS`, default 4096) row
  chunks through a bounded top-k heap, so memory stays at one chunk at any
  index size. `db.bump_vecgen()` advances the generation on every index write,
  so a rebuild — also one made by another process — invalidates the cache on the
  next query. Ranking is exact either way: the scan still covers every symbol.
  `index_stats` reports the mode (`cached`/`streaming`/`off`).
- The indexes are files in `$XDG_CACHE_HOME/semantic-memory/` (not in git), one
  directory per root; sessions with different cwd work in parallel and do not
  interfere with each other. Run `cli gc` to remove databases whose project root
  no longer exists. Indexes are disposable: a database written with another schema
  version is discarded and rebuilt from `memory/*.md` and the source tree.
