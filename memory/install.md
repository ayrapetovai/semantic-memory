# install

## Decision stream

- (2026-12-02) Install with `pipx install .[embeddings]` (or `pip install -e .[embeddings]` for development); the first embedding downloads the MiniLM model into `.models`.
- (2026-12-02) `init.py --check` reports the state without changing anything; `init.py --reindex` rebuilds the index completely; `init.py --plugin` copies the plugin into the code root and pings the bridge.
- (2026-12-02) Editable installs keep imported code inside running MCP servers or bridges, so restart OpenCode after updates; compare process start time with the last commit to distinguish live code from stale code.
- (2026-12-02, superseded 2026-12-07) `uninstall.sh` removes config entries, plugin copies, the pip package, and XDG cached index data; `--purge` also removes `.venv/`, `.models/`, and `memory/`, while deleting only `memory/` needs `--remove-memory`.
- (2026-12-07) `uninstall.py` is the cross-platform port of `uninstall.sh` (pure stdlib, Windows and Linux/macOS, same flags, dry run by default): process lookup via `ps` on Linux/macOS or the native API on Windows (Toolhelp32 snapshot + command line read from each process's PEB via ctypes, no PowerShell), memory backup via Python `tarfile`; covered by `tests/test_uninstall.py`. `uninstall.sh` is removed — `uninstall.py` is the only uninstaller.
- (2026-12-07) Hardened after review: a config that is not valid UTF-8 is skipped with a note instead of crashing the run; quoted Windows paths match the server pattern; only a top-level `plugins` array is edited and only an exact package reference counts; a locally modified tracked plugin copy is removed with `git rm -f`; on Windows `--purge` refuses to delete the venv the uninstaller runs from (rerun with the system Python); both `opencode.json` and `opencode.jsonc` are recognized at each config target.
