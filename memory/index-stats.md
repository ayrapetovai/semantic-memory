# index-stats

## Decision stream

- (2026-11-23) Index state (files, symbols, calls, languages, embeddings) is a live query via `index_stats`, not a fact. A brute-force vector scan above `ANN_WARN` symbols produces a warning there.
