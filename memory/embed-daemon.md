# embed-daemon

## Decision stream

- (2027-01-02) P18 (owner decision 2027-01-02): the embedding daemon exits EMBED_DAEMON_IDLE_SECONDS=20 s after the last embed request even with live leases (the 4060 Ti must come back between work bursts — the owner draws in ComfyUI on the same card); only index-creation calls (codeindex index_paths, facts rebuild/add) may spawn a missing daemon, query-side search passes spawn=False and degrades to the FTS-only path while the daemon is down. Gate: 425 passed + ruff.
- (2027-01-02) P18 follow-up (owner 2027-01-02): the opencode plugin bridge now rides the shared embedding daemon — index.ts spawn env gains SEMANTIC_MEMORY_EMBED_DEVICE=daemon (device pin inherited from process.env, state key matches the MCP daemons), removing the bridge's local ~3.2 GiB CUDA copy on the 4060 Ti; plugins load at startup, so it lands on the next opencode restart. No node/bun on this machine: the plugin node-test gate is locally skipped per tests/plugin/run.sh (CI enforces).
