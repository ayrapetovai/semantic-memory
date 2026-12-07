# paths

## Decision stream

- (2026-12-02) Memory defaults to the process cwd (`memory/`), not the package folder.
- (2026-12-02) Per-root code indexes are disposable and live under the XDG cache (`$XDG_CACHE_HOME/semantic-memory/<root-hash>/`); overrides are `SEMANTIC_MEMORY_MEMORY_DIR`, `SEMANTIC_MEMORY_INDEX_DIR` and `SEMANTIC_MEMORY_DB`.
- (2026-12-07) Index-database garbage collection is CLI-only (python -m semantic_memory.cli gc [--days N] [--dry-run]): gc.collect flags per-root XDG-cache databases whose root is missing or unrecorded, or older than N days, and gc.remove deletes the database plus its WAL/SHM companions; no MCP tool exposes gc.
