# codeindex

## Decision stream

- (2026-12-02) Symbol embeddings align ids by setting `start = symbols` before each file's symbol loop and assigning `idx = start + i`.
- (2026-12-02) Symbols without vectors are rebuilt on reindex: `index_root` calls `symbols_without_vectors`, and `init.py --reindex` recomputes the index completely.
- (2026-12-02) Vector alignment and missing-vector repair are covered by `test_embedding_offsets`, `test_missing_vectors_are_rebuilt`, and `test_missing_vectors_heal_again` in `tests/test_semantic_memory.py`.
- (2026-12-07) Staleness detection never re-reads file contents: freshness.py compares the file mtime stored at parse time against the disk mtime at query time, so a changed mtime marks the indexed symbols as an old snapshot until index_rebuild refreshes them — a normal search pays no hashing or re-reading cost.
