# governance

## Decision stream

- (2026-03-01) RankCache.remember must keep the cache bounded; see engine.py.
- (2026-03-02) merge_ranks is the only merge entry point; see engine.py.
- (2026-03-03) The bridge dispatches exactly one request per call; see bridge.py.
- (2026-03-04) filter_topics drops excluded topics before recall; see search.py.
- (2026-03-05) RankCache.forget must never evict a live entry.
- (2026-03-06, superseded 2026-03-07) The bridge retried failed handoffs twice in bridge.py.
- (2026-03-08) The old cache config lived in legacy/config.yaml.