# measurement

## Decision stream

- (2026-12-02) Measurement has two layers: offline retrieval gates in `bench/test_quality.py` and a reporting-only A/B session harness in `bench/ab.py`.
- (2026-12-02) Offline gates: code recall@5 >= 0.85 and MRR >= 0.6; facts precision@5 >= 0.80; zero facts from nonsense queries; chat fixtures never appear in top-5; warm recall p95 < 200 ms.
- (2026-12-02) The offline fixture measures code recall@5 1.00, MRR 0.97, facts precision@5 0.94, nonsense queries with 0 injected facts, and warm recall p95 around 5 ms.
- (2026-12-02) Session statistics come from `opencode session export <sid>`; the export has message tokens but not the system prompt, so injected memory size is inferred from differences between conditions.
- (2026-12-02) Head-to-head literal questions found@5: semantic-memory answers 10/12 at about 0.7 KB per query; ripgrep answers 10/12 at about 1.3 KB per query; semantic-memory without embeddings is 7/12.
- (2026-12-02) Head-to-head paraphrased questions found@5: semantic-memory 4/5, ripgrep 0/5; semantic-memory without embeddings is 2/5.
- (2026-12-02) Head-to-head memory questions: semantic-memory finds answers 5/6 with natural wording; ripgrep finds 1/6 using the question words and 6/6 only with the exact stored term.
- (2026-12-02) Recall floor: keep `MIN_VECTOR_SIM` at 0.45. Do not set a plugin `minSim` default that diverges from it: the plugin's hardcoded 0.45 fallback (`index.ts`) is the floor itself, so the floor holds.
- (2026-12-02) Latency: warm MCP calls take roughly 8-24 ms; a fresh CLI process costs about 1 s because it reloads the embedding model. Use the MCP server or plugin for interactive work.
- (2026-12-07) The no-embeddings fallback-sim gate works by putting a sitecustomize.py on PYTHONPATH that blocks the optional tree_sitter/fastembed imports, so tests needing them skip cleanly (baseline 30 skips) while everything else runs; the command is recorded in bench/usefulness.md's run-log gate lines.
