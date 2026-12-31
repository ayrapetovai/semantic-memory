# codeindex

## Decision stream

- (2026-12-02) Symbol embeddings align ids by setting `start = symbols` before each file's symbol loop and assigning `idx = start + i`.
- (2026-12-02) Symbols without vectors are rebuilt on reindex: `index_root` calls `symbols_without_vectors`, and `init.py --reindex` recomputes the index completely.
- (2026-12-02) Vector alignment and missing-vector repair are covered by `test_embedding_offsets`, `test_missing_vectors_are_rebuilt`, and `test_missing_vectors_heal_again` in `tests/test_semantic_memory.py`.
- (2026-12-07) Staleness detection never re-reads file contents: freshness.py compares the file mtime stored at parse time against the disk mtime at query time, so a changed mtime marks the indexed symbols as an old snapshot until index_rebuild refreshes them — a normal search pays no hashing or re-reading cost.
- (2026-12-31) Bug recorded and fixed the same day, option (a) (`d7ad5e2`; PLAN.md "BUG" section): zero-symbol files (re-export facades, constants-only modules) DID get a `file` row but no sym/FTS/vector rows — the P9 flush works, the index was fresh — so `code` (sym_fts/sym_vec only) could not reach their content, the module docstring of every file was never indexed (the parser emits def/class symbols only), and `outline`/`file_outline` misreported them as "not indexed" (querying `sym` first). Evidence: tg-cli index DB — tg_cli/agentd_ops.py and tg_cli/harness.py had file rows ("python: no symbols") with 0 sym rows. Fix: honest outline (file row first; `not_indexed_reason` for real misses) + a preamble pseudo-symbol kind="module" per file (docstring/header/imports/__all__; the whole file when symbol-less; markdown skipped; symbol slot 0); PARSER_GEN bumped to 4 — existing indexes re-parse on the next full run.
