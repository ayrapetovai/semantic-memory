# install

## Decision stream

- (2026-12-02) Install with `pipx install .[embeddings]` (or `pip install -e .[embeddings]` for development); the first embedding downloads the MiniLM model into `.models`.
- (2026-12-02) `init.py --check` reports the state without changing anything; `init.py --reindex` rebuilds the index completely; `init.py --plugin` copies the plugin into the code root and pings the bridge.
- (2026-12-02) Editable installs keep imported code inside running MCP servers or bridges, so restart OpenCode after updates; compare process start time with the last commit to distinguish live code from stale code.
- (2026-12-02) `uninstall.sh` removes config entries, plugin copies, the pip package, and XDG cached index data; `--purge` also removes `.venv/`, `.models/`, and `memory/`, while deleting only `memory/` needs `--remove-memory`.
