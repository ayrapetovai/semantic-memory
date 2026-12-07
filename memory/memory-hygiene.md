# memory-hygiene

## Decision stream

- (2026-11-23) Repository memory keeps only real project decisions; topics captured from throwaway benchmark fixtures (config.toml, ui.py, probe answers) are deleted, so the store stays free of fixture-derived noise.
- (2026-11-23) Facts are deduplicated on write; run `python -m semantic_memory.cli lint` before a memory commit to catch planted duplicates and stale decisions.
- (2026-12-07) facts.add redacts credentials before writing to memory/*.md (facts.py add_fact -> redact): key=value secret names, sk-/ghp_/AKIA tokens, Bearer values, and 40+ char hex strings. The pattern list is deliberately high-confidence only — a false positive costs one masked word, a false negative commits a credential into a git-tracked file.
