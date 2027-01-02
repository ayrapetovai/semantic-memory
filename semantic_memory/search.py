r"""Search: hybrid FTS5 (exact tokens) + vectors (meaning), merged by rank.

Two areas — facts (memory\*.md) and code symbols — are ranked separately and never
mixed: the LLM finds the code first, then requests only the symbol body it needs.
"""

import difflib
import heapq
import math
import os
import re
import sqlite3
from collections import OrderedDict

from . import codeindex, codeparse, config, db, embed, freshness as fresh

TOKEN_RE = re.compile(r"[A-Za-zА-Яа-яЁё0-9_]+")
UNINDEXED_PATHS_MAX = 50

# P3.1 lexical noise floor. FTS is OR-token matching, so one shared stopword
# can dress noise up as evidence: a fully OOV question ("When is the flamingo
# carousel migrating to staging?") used to return stopword hits at ~0.015
# instead of miss guidance. Filtering STOPWORDS from query tokens removes
# that class deterministically (falls back to the raw tokens when everything
# is filtered, so a literal stopword query still searches).
# A stronger companion rule (FTS-only hits must share >=2 content tokens once
# the query carries >=4) was implemented and measured, then dropped: exact-
# token FTS has no stemming, so prose questions share exactly one token form
# with their answer ("floors"/"floor", "secrets"/"secret", "redaction"/
# "redacted") and the rule dropped legitimate hits — the bench's "memory
# directory follows cwd" and the T9 recall-floor fact both vanished. See the
# P3.1 execution note in PLAN.md for the evidence.
STOPWORDS = frozenset("""
a about above after again against all also am an and any are as at be because
been before being below between both but by can cannot could did do does
doing down during each either else even ever every few for from further had
has have having he her here hers herself him himself his how i if in into is
it its itself just may me might more most much must my myself no nor not of
off on only or other our ours out over own per same she should since so some
such than that the their theirs them themselves then there these they this
those though through thus to too under until up upon us was we were what when
where whether which while who whom whose why will with within without would
yet you your yours
""".split())

# P7.2 subquestion coverage (finding F5, bench/usefulness.md). A compound
# question ("Who calls X, and why did we keep Y?") shares one ranking across
# its halves; as the corpus grew, the "why" answer slid one rank below the
# default k and every run needed a narrowed second call (four runs in a row on
# the grown corpus). The fix is conservative: split only on explicit markers,
# only when every clause carries real content, and cover the per-subquery
# rankings by round-robin, so each subquestion's best keeps a slot. The output
# stays capped at the caller's k — token cost keeps its shape — and an OOV
# question never arms: its halves rank nothing either, so the split cannot
# manufacture evidence.
SUBQUERY_MARKERS = (", and ", " and ", "; ", ", ")
SUBQUERY_MAX = 3
SUBQUERY_MIN_CONTENT_TOKENS = 2

# P2.4 fact -> code links: a bullet that names a file or a `Class.method` gets a
# link into the index, resolved at query time so links follow the index state
# instead of a rebuild stamp. The extensions cover the indexed languages plus
# the common config/doc types; code extensions resolve against the `file`
# table, non-code ones against the project filesystem (P3.2). A token that
# resolves to nothing is dropped.
LINK_EXTS = ("py", "js", "jsx", "ts", "tsx", "mjs", "cjs", "go", "rs", "java",
             "kt", "c", "h", "cpp", "hpp", "cc", "rb", "php", "cs", "md",
             "toml", "yaml", "yml", "json", "ini", "cfg", "sh", "bash", "sql",
             "html", "css", "scss", "txt")
_FACT_PATH_RE = re.compile(
    r"\b[\w./-]+\.(?:%s)\b(?::\d+)?" % "|".join(LINK_EXTS), re.I)
_FACT_QUAL_RE = re.compile(r"\b[A-Za-z_]\w*(?:\.[A-Za-z_]\w*)+\b")


def query_tokens(query):
    """Content tokens of a query or an indexed text: word pieces minus stopwords.

    Stopword filtering (P3.1) keeps OR-matched FTS from treating "is"/"the"/
    "to" as evidence. If every token is a stopword the raw list is kept, so a
    literal query for a stopword still searches.
    """
    tokens = TOKEN_RE.findall(query)
    out = list(tokens)
    for t in tokens:
        out.extend(codeparse.split_identifiers(t))
    out = [t for t in dict.fromkeys(out) if len(t) > 1]
    content = [t for t in out if t.lower() not in STOPWORDS]
    return content or out


def _content_tokens(text):
    """query_tokens without the all-stopword fallback: real content only."""
    return [t for t in query_tokens(text) if t.lower() not in STOPWORDS]


def _split_first(text):
    """Split at the earliest compound marker; (None, None) when there is none.

    Ties prefer the longer marker, so "a, and b" splits into "a" / "b" and
    never into "a" / "and b" — the latter would leave a stopword-only clause
    and trip the content guard below anyway.
    """
    pos, size = -1, 0
    for marker in SUBQUERY_MARKERS:
        i = text.find(marker)
        if i != -1 and (pos == -1 or i < pos or (i == pos and len(marker) > size)):
            pos, size = i, len(marker)
    if pos <= 0 or pos + size >= len(text):
        return None, None
    left, right = text[:pos].strip(), text[pos + size:].strip()
    return (left, right) if left and right else (None, None)


def split_subqueries(query):
    """Split a compound question into subquestions on explicit markers (P7.2).

    Conservative by design: only SUBQUERY_MARKERS split (", and " / " and " /
    "; " / ", "), only when every clause carries at least
    SUBQUERY_MIN_CONTENT_TOKENS content tokens (stopwords already filtered),
    and at most SUBQUERY_MAX clauses are produced — the remainder keeps any
    further markers. Everything else returns the query untouched, so
    single-clause and OOV questions take the unchanged single-ranking path.
    """
    clauses = [query]
    while len(clauses) < SUBQUERY_MAX:
        left, right = _split_first(clauses[-1])
        if left is None:
            break
        clauses[-1] = left
        clauses.append(right)
    if len(clauses) < 2:
        return [query]
    if any(len(_content_tokens(c)) < SUBQUERY_MIN_CONTENT_TOKENS for c in clauses):
        return [query]
    return clauses


def _annotate(con, rows, key="file"):
    root = db.meta_get(con, "root") or os.getcwd()
    states = {}
    for row in rows:
        path = row.get(key)
        if path:
            if path not in states:
                states[path] = fresh.file_state(con, root, path)
            row["freshness"] = states[path]
    return rows


def like_escape(value):
    """Escape the LIKE wildcards so a user-supplied value matches literally."""
    return value.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


def like_contains(value):
    """LIKE pattern + escape char for a literal substring match."""
    return "%" + like_escape(value) + "%", "\\"


def like_prefix(value):
    """LIKE pattern + escape char for a literal prefix match."""
    return like_escape(value) + "%", "\\"


def _fts(con, table, query, limit, where=None, args=None):
    tokens = query_tokens(query)
    if not tokens:
        return []
    match = " OR ".join('"%s"' % t for t in tokens)
    sql = "SELECT rowid FROM %s WHERE text MATCH ?" % table
    params = [match]
    if where:
        sql += " AND " + where
        params += args or []
    sql += " ORDER BY bm25(%s) LIMIT ?" % table
    params.append(limit)
    try:
        return [r[0] for r in con.execute(sql, params).fetchall()]
    except sqlite3.OperationalError:
        return []


def _fts_count(con, table, query, limit, where=None, args=None):
    """Ranking without BM25: how many tokens appear in the document."""
    tokens = query_tokens(query)
    if not tokens:
        return []
    sql = "SELECT rowid, text FROM %s" % table
    if where:
        sql += " WHERE " + where
    rows = con.execute(sql, args or []).fetchall()
    scored = []
    for rid, text in rows:
        low = text.lower()
        hits = sum(1 for t in tokens if t in low)
        if hits:
            scored.append((hits, rid))
    scored.sort(reverse=True)
    return [rid for _, rid in scored[:limit]]


# P2.3 vector-search memory policy. Within config.VEC_CACHE_FLOATS a vector
# table is stacked once per index generation and kept in _VEC_CACHE (at most
# config.VEC_CACHE_CAP filter variants, least-recently-used eviction); over
# budget it is never stacked — it streams through a bounded top-k in
# config.VEC_STREAM_ROWS-row chunks, so memory stays at one chunk at any index
# size. Stacking is one frombuffer view over the joined BLOBs, not per-row
# Python floats. db.bump_vecgen() moves the stamp on every vector write, so a
# rebuild — including one from another process — drops these entries rather
# than answering from embeddings that no longer exist.
_VEC_CACHE = OrderedDict()


def clear_vector_cache():
    """Forget the cached matrices. Tests use it; index writes invalidate on their own."""
    _VEC_CACHE.clear()


def _db_file(con):
    listed = con.execute("PRAGMA database_list").fetchall()
    return listed[-1][2] if listed else ""


def _stack_blobs(blobs):
    """(matrix, norms) stacked from packed float32 BLOBs.

    One frombuffer view over the joined bytes: stacking 50k vectors costs a
    memcpy instead of 19M Python floats. None when numpy is unavailable or a
    BLOB is ragged — the caller then falls back to the per-row path.
    """
    try:
        import numpy as np
    except ImportError:
        return None
    try:
        dim = len(blobs[0]) // 4
        if dim == 0 or any(len(b) != len(blobs[0]) for b in blobs[1:]):
            return None
        mat = np.frombuffer(b"".join(blobs), dtype=np.float32)
        mat = mat.reshape(len(blobs), dim)
    except (BufferError, ValueError):
        return None
    norms = np.linalg.norm(mat, axis=1)
    norms[norms == 0] = 1.0
    return mat, norms


def _vector_matrix(con, table, where, args):
    """(vectors, norms, ids) for one filter variant; None if there is no table or no rows."""
    key = (_db_file(con), table, where, tuple(args or []),
           db.meta_get(con, db.VEC_GEN))
    cached = _VEC_CACHE.get(key)
    if cached is not None:
        _VEC_CACHE.move_to_end(key)  # recently used variants survive eviction
        return cached
    sql = "SELECT id, emb FROM %s" % table
    if where:
        sql += " WHERE " + where
    try:
        rows = con.execute(sql, args or []).fetchall()
    except sqlite3.OperationalError:
        return None
    if not rows:
        return None
    ids = [rid for rid, _ in rows]
    blobs = [b for _, b in rows]
    stacked = _stack_blobs(blobs)
    if stacked is not None:
        entry = (stacked[0], stacked[1], ids)
    else:
        vectors = [embed.unpack(b) for b in blobs]
        try:
            import numpy as np
            mat = np.array(vectors, dtype=np.float32)
            norms = np.linalg.norm(mat, axis=1)
            norms[norms == 0] = 1.0
            entry = (mat, norms, ids)
        except ImportError:
            norms = [math.sqrt(sum(c * c for c in v)) or 1.0 for v in vectors]
            entry = (vectors, norms, ids)
    if sum(map(len, blobs)) // 4 > config.VEC_CACHE_FLOATS:
        return entry  # over budget after all; built for this query only
    if len(_VEC_CACHE) >= config.VEC_CACHE_CAP:
        _VEC_CACHE.pop(next(iter(_VEC_CACHE)))
    _VEC_CACHE[key] = entry
    return entry


def _score_matrix(entry, query):
    """Cosine of `query` against the cached matrix, as (score, id) pairs."""
    vectors, norms, ids = entry
    try:
        import numpy as np
        scores = vectors @ np.asarray(query, dtype=np.float32)
        scores /= np.linalg.norm(query) or 1.0
        scores /= norms
        return sorted(zip(scores.tolist(), ids), key=lambda pair: pair[0], reverse=True)
    except ImportError:
        qn = math.sqrt(sum(c * c for c in query)) or 1.0
        scored = [(sum(a * b for a, b in zip(query, v)) / (qn * n), rid)
                  for (v, n), rid in zip(zip(vectors, norms), ids)]
        scored.sort(key=lambda pair: pair[0], reverse=True)
        return scored


def _exceeds_cache_budget(con, table, where, args):
    """True when the table is too large to stack into the in-memory cache.

    COUNT(*) times the vector width, both cheap probes run before stacking:
    the decision is what keeps a huge index off the stacking path, so it must
    be made before the stack, not after.
    """
    clause = " WHERE " + where if where else ""
    try:
        total = con.execute("SELECT COUNT(*) FROM %s%s" % (table, clause),
                            args or []).fetchone()[0]
        if not total:
            return False
        (width,) = con.execute("SELECT length(emb) FROM %s%s LIMIT 1"
                               % (table, clause), args or []).fetchone()
    except sqlite3.OperationalError:
        return False  # no table: _vector_matrix reports that as no rows
    return total * ((width or 0) // 4) > config.VEC_CACHE_FLOATS


def _heap_push(heap, score, rid, limit):
    """Keep (score, rid) in the min-heap of the best `limit` scores seen."""
    if len(heap) < limit:
        heapq.heappush(heap, (score, rid))
    elif score > heap[0][0]:
        heapq.heapreplace(heap, (score, rid))


def _stream_topk(con, table, where, args, query, limit, min_sim):
    """Bounded-memory cosine top-k: stream the table in chunks, keep the best scores.

    The scan still covers every vector — ranking is exact either way — but a
    table over the cache budget costs one chunk of memory per query instead of
    a full matrix, so a 200k-symbol index behaves like an 8k one.
    """
    if limit <= 0:
        return []
    clause = " WHERE " + where if where else ""
    heap = []  # min-heap of (score, id): the best `limit` scores seen so far
    try:
        import numpy as np
        q = np.asarray(query, dtype=np.float32)
        qnorm = float(np.linalg.norm(q)) or 1.0
    except ImportError:
        np = None
        qnorm = math.sqrt(sum(c * c for c in query)) or 1.0
    cur = con.execute("SELECT id, emb FROM %s%s" % (table, clause), args or [])
    while True:
        batch = cur.fetchmany(config.VEC_STREAM_ROWS)
        if not batch:
            break
        stacked = _stack_blobs([b for _, b in batch]) if np is not None else None
        if stacked is not None:
            mat, norms = stacked
            scores = (mat @ q) / qnorm / norms
            for score, (rid, _) in zip(scores.tolist(), batch):
                if min_sim is None or score >= min_sim:
                    _heap_push(heap, score, rid, limit)
        else:
            # No numpy, or a ragged BLOB: score row by row in Python.
            for rid, blob in batch:
                vec = embed.unpack(blob)
                score = (sum(a * b for a, b in zip(query, vec))
                         / (qnorm * (math.sqrt(sum(c * c for c in vec)) or 1.0)))
                if min_sim is None or score >= min_sim:
                    _heap_push(heap, score, rid, limit)
    return sorted(heap, reverse=True)


def _rank(con, table, query, limit, where=None, args=None, min_sim=None):
    """Cosine top-`limit` of one vector table against a query vector.

    Within the cache budget the table is stacked once per generation and kept;
    over budget it streams through the heap, so memory stays bounded either way.
    """
    key = (_db_file(con), table, where, tuple(args or []),
           db.meta_get(con, db.VEC_GEN))
    cached = _VEC_CACHE.get(key)
    if cached is not None:
        _VEC_CACHE.move_to_end(key)
        scored = _score_matrix(cached, query)
    elif _exceeds_cache_budget(con, table, where, args):
        return _stream_topk(con, table, where, args, query, limit, min_sim)
    else:
        entry = _vector_matrix(con, table, where, args)
        if entry is None:
            return []
        scored = _score_matrix(entry, query)
    if min_sim is not None:
        scored = [pair for pair in scored if pair[0] >= min_sim]
    return scored[:limit]


def _vec(con, table, query, limit, where=None, args=None, min_sim=None,
         return_scores=False):
    vectors = embed.embed([query[:config.MAX_EMBED_CHARS]], spawn=False)
    if not vectors:
        return []
    scored = _rank(con, table, vectors[0], limit, where, args, min_sim)
    return scored if return_scores else [rid for _, rid in scored]


def merge(ranks, window=60):
    """Reciprocal rank fusion: 1/(window+rank) over each list."""
    scores = {}
    for lst in ranks:
        for rank, rid in enumerate(lst, start=1):
            scores[rid] = scores.get(rid, 0.0) + 1.0 / (window + rank)
    return sorted(scores.items(), key=lambda kv: kv[1], reverse=True)


def _via(rid, fts_ids, vec_ids):
    """Provenance of a fused hit: both, fts or vec."""
    if rid in fts_ids:
        return "both" if rid in vec_ids else "fts"
    return "vec"


def _fact_where(topic, exclude_topics):
    """WHERE fragment over the fact/topic columns (None when nothing is filtered)."""
    clauses, args = [], []
    if topic:
        clauses.append("topic = ?")
        args.append(topic)
    if exclude_topics:
        clauses.append("topic NOT IN (%s)" % ", ".join("?" * len(exclude_topics)))
        args.extend(exclude_topics)
    return " AND ".join(clauses) if clauses else None, args


def _fact_vec_where(topic, exclude_topics):
    inner, args = _fact_where(topic, exclude_topics)
    return ("id IN (SELECT id FROM fact WHERE %s)" % inner, args) if inner else (None, [])


def _fs_link(con, tok):
    """Filesystem existence check for a non-code path token under the root (P3.2).

    Exact-path only: a bare basename (`app.yaml` with no directory) stays
    unresolved, by the same standard that drops ambiguous code basenames. The
    directory gates mirror the code walk — segments in SKIP_DIRS and hidden
    directories outside ALLOW_DOT_DIRS drop — so a link never points into a
    directory the index refuses to see, and safe_path keeps `..` and symlinks
    inside the root. One stat per token, no walk.
    """
    parts = tok.split("/")
    if len(parts) < 2:
        return None
    for d in parts[:-1]:
        if d in config.SKIP_DIRS or (d.startswith(".") and d not in config.ALLOW_DOT_DIRS):
            return None
    if os.path.splitext(tok)[1].lower() in config.SKIP_SUFFIXES:
        return None
    root = db.meta_get(con, "root")
    if not root:
        return None
    full = config.safe_path(root, tok)
    return tok if full is not None and os.path.isfile(full) else None


def _file_link(con, tok):
    """Indexed path for a path-like token: exact match, else a unique suffix.

    Code extensions resolve against the `file` table. Non-code extensions
    (yaml, md, json, ...) fall back to a filesystem existence check under the
    project root (P3.2): the table holds code-indexed files only, so a bullet
    naming `config/app.yaml` resolves against the tree, not the index. A bare
    `service.py` with two such files in the tree resolves to nothing — an
    ambiguous reference is noise, not a link.
    """
    if os.path.splitext(tok)[1].lower() not in config.CODE_EXT:
        return _fs_link(con, tok)
    row = con.execute("SELECT path FROM file WHERE path = ?", (tok,)).fetchone()
    if row:
        return row[0]
    rows = con.execute("SELECT path FROM file WHERE path LIKE ? ESCAPE ?",
                       ("%/" + like_escape(tok), "\\")).fetchall()
    return rows[0][0] if len(rows) == 1 else None


def _qual_link(con, tok):
    """Stored spelling of a `Class.method` token, matched case-insensitively."""
    row = con.execute("SELECT qual FROM sym WHERE LOWER(qual) = LOWER(?) LIMIT 1",
                      (tok,)).fetchone()
    return row[0] if row else None


def fact_links(con, text):
    """Index references a fact bullet mentions (P2.4).

    Path-like tokens (known source/config extensions, optional `:line` suffix)
    resolve to files: code extensions against the index — exact path first,
    then a unique `/token` suffix — and non-code extensions against the
    project filesystem, exact path only (P3.2). Dotted tokens resolve to
    symbol quals, case-insensitively, and keep the stored spelling. Everything
    else — version numbers, URLs, prose — resolves to nothing and is dropped,
    so an ordinary bullet links to nothing.
    """
    links, seen = [], set()
    for m in _FACT_PATH_RE.finditer(text):
        tok = re.sub(r":\d+$", "", m.group(0))
        if tok.startswith("./"):
            tok = tok[2:]
        key = tok.lower()
        if not tok or key in seen:
            continue
        seen.add(key)
        path = _file_link(con, tok)
        if path and path not in links:
            links.append(path)
    masked = _FACT_PATH_RE.sub(" ", text)  # `service.py` is a file, not a qual
    for m in _FACT_QUAL_RE.finditer(masked):
        tok = m.group(0)
        key = tok.lower()
        if key in seen:
            continue
        seen.add(key)
        qual = _qual_link(con, tok)
        if qual and qual not in links:
            links.append(qual)
    return links


_MENTION_RE = re.compile(r"[\w./-]+")


def _mention_tokens(text):
    """Broad path-like tokens of a fact body, normalised (P4.1 mention route).

    Wider than _FACT_PATH_RE: extensionless paths (`docs/architecture`) and
    case variants are included too. Edge punctuation is stripped; whether a
    token resolves is the caller's job, so ambiguous and dead tokens stay
    governed by the P3.2 rules.
    """
    out = set()
    for tok in _MENTION_RE.findall(text):
        t = tok[2:] if tok.startswith("./") else tok.lstrip("/")
        t = t.rstrip(".")
        if t:
            out.add(t)
    return out


def _governs(con, text, targets, quals):
    """How one fact governs a decisions_for query: "link", "mention" or None.

    Link route: a resolved fact link equals a target file (case-insensitive).
    Mention route: the fact body names a target path as a token — equal
    case-insensitively — and the token resolves under the P3.2 rules, so
    ambiguous and dead tokens govern nothing. Qual route: the fact names a
    matched qual as a dotted token, case-insensitively; path tokens are
    masked first, the same way fact_links does.
    """
    if targets:
        for link in fact_links(con, text):
            if link.lower() in targets:
                return "link"
        for tok in _mention_tokens(text):
            if tok.lower() in targets and _file_link(con, tok) is not None:
                return "mention"
    if quals:
        masked = _FACT_PATH_RE.sub(" ", text)  # a path token is not a qual
        for m in _FACT_QUAL_RE.finditer(masked):
            if m.group(0).lower() in quals:
                return "mention"
    return None


def decisions_for(con, path=None, symbol=None, k=10):
    """The decisions that govern a file or symbol (P4.1).

    Inverts fact_links: "what did this project decide about this code?" —
    the behavioral-sanity query. A fact governs a file when one of its
    resolved links equals the file, or the fact body names the file path as
    an unambiguous token (case-insensitive). A symbol governs through its
    owning file(s) — resolved like the `symbol` tool — plus facts naming any
    matched qual as a token. With both arguments the symbol is narrowed to
    the path and the two governances union.

    Resolution stays query-time (the P3.2 precedent: no stored link table,
    links follow file moves), so the cost is O(active facts) per call. Only
    active bullets can govern: the fact table holds neither archived nor
    superseded ones.

    Returns {"hits": [...], "total": n}; hits carry topic, num, text, added
    and via ("link" or "mention"), ordered by topic then num, and total
    counts what k dropped.
    """
    path = (path or "").replace("\\", "/").strip()
    path = path[2:] if path.startswith("./") else path.lstrip("/")
    files = {path} if path else set()
    quals = set()
    if symbol:
        rows = symbol_by_name(con, symbol, 50, path_filter=path or None)
        files.update(r["file"] for r in rows)
        quals.update(r["qual"].lower() for r in rows)
    targets = {f.lower() for f in files}
    hits, total = [], 0
    for topic, num, text, added in con.execute(
            "SELECT topic, num, text, added FROM fact ORDER BY topic, num"):
        via = _governs(con, text, targets, quals)
        if via:
            total += 1
            if len(hits) < k:
                hits.append({"topic": topic, "num": num, "text": text,
                             "added": added, "via": via})
    return {"hits": hits, "total": total}


def search_facts(con, query, k=5, topic=None, use_embed=True, exclude_topics=None,
                 min_sim=None):
    """Facts ranked by hybrid FTS + vectors.

    Vector-only hits below `min_sim` (config.MIN_VECTOR_SIM by default) are
    dropped before fusion, so a nonsense query returns nothing instead of the
    nearest five bullets. A vector-only hit with no shared query token must be
    very similar (config.MIN_VECTOR_STRONG_SIM) — gibberish can score 0.5
    against an unrelated short bullet. `exclude_topics` keeps prompt/compaction
    noise out.

    The FTS side has its own floor since P3.1: stopwords are filtered from the
    query tokens, so an OOV question cannot ride "is"/"the"/"to" into an answer.

    Since P7.2 a compound question is split into subquestions
    (`split_subqueries`); each half is ranked exactly as a single query, and
    the per-subquery lists are round-robin interleaved and deduped, capped at
    k — the output size never grows, and each subquestion's best keeps a slot
    (F5 coverage). Single-clause and OOV questions take the unchanged
    single-ranking path.
    """
    subqueries = split_subqueries(query)
    if len(subqueries) == 1:
        return _rank_facts(con, query, k, topic, use_embed, exclude_topics, min_sim)
    per = [_rank_facts(con, sub, k, topic, use_embed, exclude_topics, min_sim)
           for sub in subqueries]
    out, seen = [], set()
    for rank in range(k):
        for hits in per:
            if rank < len(hits) and hits[rank]["id"] not in seen:
                seen.add(hits[rank]["id"])
                out.append(hits[rank])
                if len(out) >= k:
                    return out
    return out


def _rank_facts(con, query, k, topic, use_embed, exclude_topics, min_sim):
    """One subquestion's ranked facts: the hybrid ranking exactly as before P7.2."""
    want = max(40, k * 4) if topic else max(20, k * 4)
    if min_sim is None:
        min_sim = config.MIN_VECTOR_SIM
    where, args = _fact_where(topic, exclude_topics)
    vec_where, vec_args = _fact_vec_where(topic, exclude_topics)
    if use_embed:
        fts = _fts(con, "fact_fts", query, want, where, args)
        vec_scored = _vec(con, "fact_vec", query, want, vec_where, vec_args,
                          min_sim, return_scores=True)
        vec = [rid for _, rid in vec_scored]
        ranks = [fts, vec]
    else:
        fts, vec = _fts_count(con, "fact_fts", query, want, where, args), []
        vec_scored = []
        ranks = [fts]
    fts_ids, vec_ids = set(fts), set(vec)
    sims = {rid: sim for sim, rid in vec_scored}
    query_words = set(query_tokens(query))
    out = []
    for rid, score in merge(ranks):
        row = con.execute("SELECT topic, num, text, added, superseded FROM fact "
                          "WHERE id = ?", (rid,)).fetchone()
        if not row:
            continue
        via = _via(rid, fts_ids, vec_ids)
        if via == "vec" and not (query_words & set(query_tokens(row[2]))):
            if sims.get(rid, 0.0) < config.MIN_VECTOR_STRONG_SIM:
                continue
        hit = {"id": rid, "score": round(score, 4), "topic": row[0],
               "num": row[1], "text": row[2], "added": row[3],
               "superseded": row[4], "via": via}
        links = fact_links(con, row[2])
        if links:
            hit["links"] = links  # the bullet names files/symbols of the index
        out.append(hit)
        if len(out) >= k:
            break
    return out


def _anchored_glob(glob):
    """Glob → SQL REGEXP pattern; REGEXP searches, so anchor both ends."""
    return "^(?:" + config.glob_regex(glob).pattern + ")$"


def search_symbols(con, query, k=8, lang=None, path_filter=None, use_embed=True,
                   fast=False, min_sim=None, scope="all", glob=None, exclude_glob=None,
                   dedupe=True):
    r"""Hybrid symbol search: exact tokens (FTS) + meaning (vectors).

    A vector hit below `min_sim` (config.MIN_VECTOR_SIM) is dropped, and a hit
    found by vectors alone — sharing no query token with the symbol's own name,
    signature or docstring — must be very close (config.MIN_VECTOR_STRONG_SIM),
    exactly as in search_facts. Without this floor a nonsense query returns the
    nearest symbols, which an LLM reads as an answer; with it an empty result is
    a real signal to refine the query or fall back to grep. The exception is thin
    lexical evidence: when exact tokens find fewer than `k` symbols, vector-only
    hits that already cleared `min_sim` are kept, so a reworded question does not
    come back empty when meaning did match. `via` and `sim` say how each hit was
    found: the RRF `score` is rank fusion, not confidence.

    Since P3.1 the FTS side has a floor of its own: stopwords are filtered from
    the query tokens, so an OOV question cannot ride "is"/"the"/"to" into an
    answer.

    Scoping: `scope` restricts to test/bench/fixture paths ("tests"), excludes
    them ("source") or keeps everything ("all", the default); `glob` and
    `exclude_glob` filter root-relative paths with the same semantics as
    text_search's glob. Both run in SQL, so filtered candidates never reach the
    fusion. In the default ranking hits on test-like paths are scaled by
    config.CODE_TEST_PENALTY — visible, but below comparable source hits. With
    `dedupe` (default) hits sharing a symbol name collapse to the best one, so
    an implementation wins over a same-named test helper.

    The vector branch is adaptive (P1.4): when exact tokens already fill `k`
    distinct symbol names the query is not embedded and the matrix is not
    scanned, so an exact query costs the same on a large index as on a small
    one; paraphrases (weak FTS) still get the full hybrid treatment. A
    candidate counts toward the fill only when its indexed text really
    carries the query: at least `min(2, n)` of its content tokens and at
    least half of them (n = the query's content-token count). Scattered
    single-word matches — a common word hitting docstrings across the whole
    index, the shape a question in another language takes — are weak
    evidence and no longer suppress the meaning branch; a literal phrase or
    identifier match covers the floor and keeps the fast path.
    `fast=True` restricts the search to bm25 exact-token ranking with no model
    inference at all.
    """
    if scope not in ("all", "source", "tests"):
        raise ValueError("scope must be 'all', 'source' or 'tests'")
    want = max(k * 4, 24)
    if min_sim is None:
        min_sim = config.MIN_VECTOR_SIM
    # Path conditions, shared by the FTS and vector branches.
    path_conds = []
    if path_filter:
        pattern, escape = like_contains(path_filter)
        path_conds.append(("file LIKE ? ESCAPE ?", [pattern, escape]))
    if scope != "all":
        frag = "file REGEXP ?" if scope == "tests" else "NOT (file REGEXP ?)"
        path_conds.append((frag, [config.TEST_PATH_RE.pattern]))
    if glob:
        path_conds.append(("file REGEXP ?", [_anchored_glob(glob)]))
    if exclude_glob:
        path_conds.append(("NOT (file REGEXP ?)", [_anchored_glob(exclude_glob)]))
    clauses = []
    args = []
    if lang:
        clauses.append("lang = ?")
        args.append(lang)
    for frag, sub in path_conds:
        clauses.append(frag)
        args.extend(sub)
    where = " AND ".join(clauses) if clauses else None
    vec_clauses = []
    vec_args = []
    if lang:
        vec_clauses.append(
            "id IN (SELECT sym.id FROM sym JOIN file ON sym.file = file.path "
            "WHERE file.lang = ?)")
        vec_args.append(lang)
    for frag, sub in path_conds:
        vec_clauses.append("id IN (SELECT sym.id FROM sym WHERE %s)" % frag)
        vec_args.extend(sub)
    vec_where = " AND ".join(vec_clauses) if vec_clauses else None
    query_words = set(query_tokens(query))
    if use_embed or fast:
        fts = _fts(con, "sym_fts", query, want, where, args)
        # Vectors answer meaning questions. When exact tokens already fill the
        # answer — or the caller asked for the fast mode — skip the query
        # embedding and the whole-matrix scan; the cost of an exact query stops
        # depending on the size of the index. FTS returns candidates, not
        # answers: dedupe collapses hits sharing a name, so the fill test is
        # the count of distinct symbol names among the candidates — and a
        # candidate counts only when its indexed text really carries the
        # query (coverage rule below). Scattered single-word matches are the
        # weak lexical case the vector branch exists for: a question in
        # another language shares common words with docstrings across the
        # whole index, and that wall of prose must not suppress the meaning
        # branch. A literal phrase or identifier match covers the floor and
        # keeps the fast path.
        if fast:
            vec_scored = []
        else:
            marks = ",".join("?" * len(fts))
            rows = con.execute(
                "SELECT qual, sig, body, doc FROM sym WHERE id IN (%s)" % marks,
                fts).fetchall()
            # Coverage rule: the candidate's indexed text (the same fields
            # fts_text concatenates) must cover >= min(2, n) query content
            # tokens and at least half of them.
            n_words = len(query_words)
            floor = min(2, n_words)
            names = set()
            for qual, sig, body, doc in rows:
                covered = len(query_words & set(query_tokens(
                    "%s %s %s %s" % (qual, sig or "", body or "", doc or ""))))
                if covered >= floor and covered * 2 >= n_words:
                    names.add(qual.rsplit(".", 1)[-1])
            vec_scored = ([] if len(names) >= k else
                          _vec(con, "sym_vec", query, want, vec_where, vec_args,
                               min_sim, return_scores=True))
        vec = [rid for _, rid in vec_scored]
        ranks = [fts, vec]
    else:
        fts = _fts_count(con, "sym_fts", query, want, where, args)
        vec, vec_scored = [], []
        ranks = [fts]
    fts_ids, vec_ids = set(fts), set(vec)
    sims = {rid: s for s, rid in vec_scored}
    # Fewer exact-token hits than the caller asked for: the vector branch is the
    # only thing that can fill the answer, so min_sim is the bar instead of the
    # stricter MIN_VECTOR_STRONG_SIM.
    thin = use_embed and len(fts) < k
    out = []
    for rid, score in merge(ranks):
        row = con.execute(
            "SELECT file, qual, kind, start, end, sig, doc FROM sym WHERE id = ?",
            (rid,)).fetchone()
        if not row:
            continue
        via = _via(rid, fts_ids, vec_ids)
        own_text = "%s %s %s" % (row[1], row[5] or "", row[6] or "")
        if via == "vec":
            own = set(query_tokens(own_text))
            if not (query_words & own) and sims.get(rid, 0.0) < config.MIN_VECTOR_STRONG_SIM:
                if not thin:
                    continue
        out.append({"id": rid, "score": round(score, 4), "via": via,
                    "sim": round(sims[rid], 3) if rid in sims else None,
                    "file": row[0], "qual": row[1], "kind": row[2], "start": row[3],
                    "end": row[4], "sig": row[5], "doc": row[6]})
    # Test/bench/fixture paths stay visible in the default ranking, but sink
    # below comparable source hits. scope has already filtered in SQL, so only
    # "all" needs the penalty.
    if scope == "all":
        for item in out:
            if config.is_test_path(item["file"]):
                item["score"] = round(item["score"] * config.CODE_TEST_PENALTY, 4)
        out.sort(key=lambda it: it["score"], reverse=True)
    if dedupe:
        seen = set()
        kept = []
        for item in out:
            name = item["qual"].rsplit(".", 1)[-1]
            if name not in seen:
                seen.add(name)
                kept.append(item)
        out = kept
    return _annotate(con, out[:k])


def symbol_by_name(con, name, k=8, path_filter=None):
    """Exact name or qual → symbols; exact matches first, optionally by path."""
    name = name.strip()
    prefix = "SELECT id, file, qual, kind, start, end, sig, doc FROM sym WHERE "
    suffix = " ORDER BY length(qual), file LIMIT ?"
    path_sql, path_args = "", []
    if path_filter:
        pattern, escape = like_contains(path_filter)
        path_sql = " AND file LIKE ? ESCAPE ?"
        path_args = [pattern, escape]
    rows = con.execute(
        prefix + "(qual = ? OR name = ?)" + path_sql + suffix,
        (name, name, *path_args, k)).fetchall()
    if not rows:
        pattern, escape = like_prefix(name)
        rows = con.execute(
            prefix + "(qual LIKE ? ESCAPE ? OR name LIKE ? ESCAPE ?)"
            + path_sql + suffix,
            (pattern, escape, pattern, escape, *path_args, k)).fetchall()
    return _annotate(con, [
        {"id": r[0], "file": r[1], "qual": r[2], "kind": r[3],
         "start": r[4], "end": r[5], "sig": r[6], "doc": r[7]}
        for r in rows])


def symbol_candidates(con, name, k=5):
    """Nearest indexed symbols for a miss, with a simple similarity score."""
    name = (name or "").strip()
    if not name:
        return []
    total = con.execute("SELECT COUNT(*) FROM sym").fetchone()[0]
    sql = "SELECT id, file, qual, kind, start FROM sym "
    if total <= 5000:
        rows = con.execute(sql + "LIMIT 5000").fetchall()
    else:
        pattern, escape = like_contains(name)
        rows = con.execute(
            sql + "WHERE qual LIKE ? ESCAPE ? OR name LIKE ? ESCAPE ? LIMIT 500",
            (pattern, escape, pattern, escape)).fetchall()
    low = name.lower()
    scored = []
    for rid, file, qual, kind, start in rows:
        if not qual:
            continue
        ratio = difflib.SequenceMatcher(None, low, qual.lower()).ratio()
        scored.append((ratio, len(qual), rid, file, qual, kind, start))
    scored.sort(key=lambda row: (-row[0], row[1], row[4]))
    return [{"id": row[2], "file": row[3], "qual": row[4], "kind": row[5],
             "start": row[6], "score": round(row[0], 3)}
            for row in scored[:k] if row[0] > 0.35]


def symbol_body(con, rid):
    row = con.execute("SELECT file, qual, kind, start, end, body FROM sym "
                      "WHERE id = ?", (rid,)).fetchone()
    if not row:
        return None
    item = {"file": row[0], "qual": row[1], "kind": row[2], "start": row[3],
            "end": row[4], "body": row[5][:config.MAX_BODY_CHARS]}
    return _annotate(con, [item])[0]


def callers(con, name, k=20):
    """Call sites of a symbol, including module-level calls (owner is None).

    `line` is the call site, not the owner's start line. One row per call site:
    module-level calls have sym_id NULL, so COALESCE falls back to the call's own
    file and MAX ignores the NULL when an owned row exists.
    """
    rows = con.execute(
        "SELECT COALESCE(s.file, c.file) AS file, MAX(s.qual), MAX(s.kind), c.line "
        "FROM call c LEFT JOIN sym s ON s.id = c.sym_id "
        "WHERE (c.callee = ? OR c.callee_qual = ?) "
        "GROUP BY COALESCE(s.file, c.file), c.line "
        "ORDER BY COALESCE(s.file, c.file), c.line LIMIT ?",
        (name, name, k)).fetchall()
    return _annotate(con, [
        {"file": r[0], "qual": r[1], "kind": r[2], "line": r[3]}
        for r in rows])


def review_callers(con, qual, k=20):
    """Call sites of one symbol for a review brief: qual match plus bare name.

    Same call graph as `callers`, matched the way a reviewer asks about a file's
    symbols: a method is found by its qual (call records that carry
    ``Class.method``, e.g. `self.load()` inside the class) and by its bare name
    (records that carry only ``load(...)`` — the receiver is a variable, so its
    "qual" is the receiver's name, not the class). One query, one row per call
    site; no freshness annotation — a review brief carries file-level freshness.
    """
    name = qual.rsplit(".", 1)[-1]
    rows = con.execute(
        "SELECT COALESCE(s.file, c.file) AS file, MAX(s.qual), MAX(s.kind), c.line "
        "FROM call c LEFT JOIN sym s ON s.id = c.sym_id "
        "WHERE (c.callee = ? OR c.callee_qual = ?) "
        "GROUP BY COALESCE(s.file, c.file), c.line "
        "ORDER BY COALESCE(s.file, c.file), c.line LIMIT ?",
        (name, qual, k)).fetchall()
    return [{"file": r[0], "qual": r[1], "kind": r[2], "line": r[3]}
            for r in rows]


def _sym_by(con, column, target, call_file):
    """Definition for a qualified alias or a bare name, preferring the call's file."""
    row = con.execute(
        "SELECT file, start, kind FROM sym WHERE %s = ? "
        "ORDER BY CASE WHEN file = ? THEN 0 ELSE 1 END, length(qual), id LIMIT 1"
        % column,
        (target, call_file)).fetchone()
    return row


def _callee_target(con, callee, callee_qual, call_file, call_line, call_kind):
    """Best-effort definition location for a call target.

    A qualified alias (`Store.load`) matches a symbol's qual. A bare callee also
    matches a symbol's name, so a method reached through a receiver variable
    (`store.load(...)`) still points at `Store.load` rather than the call site.
    Unresolved externals keep the call site, which is where the LLM should look.
    """
    candidates = [t for t in (callee_qual, callee) if t]
    for target in dict.fromkeys(candidates):
        row = _sym_by(con, "qual", target, call_file)
        if row:
            return row[0], row[1], row[2] or call_kind
        if target == callee:
            row = _sym_by(con, "name", target, call_file)
            if row:
                return row[0], row[1], row[2] or call_kind
    return call_file, call_line, call_kind


def callees(con, qual, k=30):
    """Call targets of a symbol with their best-known definition location."""
    rows = con.execute(
        "SELECT c.callee, c.callee_qual, c.file, c.line, c.kind "
        "FROM call c JOIN sym s ON s.id = c.sym_id WHERE s.qual = ? "
        "ORDER BY c.file, c.line, c.callee", (qual,)).fetchall()
    out = []
    seen = set()
    for callee, callee_qual, call_file, call_line, call_kind in rows:
        file, line, kind = _callee_target(
            con, callee, callee_qual, call_file, call_line, call_kind)
        key = (callee, file, line, kind)
        if key in seen:
            continue
        seen.add(key)
        out.append({"callee": callee, "file": file, "line": line,
                    "kind": kind})
        if len(out) >= k:
            break
    return out


def references(con, name, k=25):
    rows = con.execute("SELECT file, line FROM ref WHERE name = ? LIMIT ?",
                       (name, k)).fetchall()
    return _annotate(con, [{"file": r[0], "line": r[1]} for r in rows])


def _dupe_normalize(body):
    """The form the dupes similarity gate reads: lowercase, whitespace collapsed.

    This is the exact normalization the CODE_DUPE_SIM threshold was tuned on, so
    the gate and the tuning agree on what "similar" means.
    """
    return " ".join((body or "").lower().split())


def _dupe_sim(a, b, min_sim):
    """SequenceMatcher ratio of two normalized bodies, or 0.0 when a cheap upper
    bound already proves the pair is below `min_sim`. real_quick_ratio() and
    quick_ratio() are both upper bounds on ratio(), so skipping on them never
    drops a pair that would have reached the threshold."""
    if not a or not b:
        return 0.0
    matcher = difflib.SequenceMatcher(None, a, b)
    if matcher.real_quick_ratio() < min_sim or matcher.quick_ratio() < min_sim:
        return 0.0
    return matcher.ratio()


def _dupe_endpoint(row):
    """One side of a dupe pair: where it lives and what it is."""
    return {"file": row[1], "qual": row[3], "kind": row[4],
            "start": row[5], "end": row[6]}


def find_dupes(con, scope="source", min_sim=None, path_filter=None, limit=40):
    """Cross-file copy-paste candidates: same name, similar body.

    Name alone is the false-positive source — `summarize` in three files is three
    unrelated functions — so a pair is only reported once its normalized bodies
    reach `min_sim` (config.CODE_DUPE_SIM). `scope` restricts which paths count,
    with the same rules as code search: "source" (default) keeps source-source
    pairs, "tests" only test pairs, "all" keeps everything. Returns a dict with
    the kept pairs (sorted by similarity), how many were set aside by scope, and
    any name groups that hit the per-name comparison bound.
    """
    if scope not in ("all", "source", "tests"):
        raise ValueError("scope must be 'all', 'source' or 'tests'")
    if min_sim is None:
        min_sim = config.CODE_DUPE_SIM
    path_where, path_args = "", []
    if path_filter:
        pattern, escape = like_contains(path_filter)
        path_where = "file LIKE ? ESCAPE ?"
        path_args = [pattern, escape]
    # Cheap pass first (no bodies): only names living in more than one file can
    # be cross-file dupes, so the body comparison never touches unique names.
    files_by_name = {}
    query = "SELECT name, file FROM sym"
    if path_where:
        query += " WHERE " + path_where
    for name, file in con.execute(query, path_args):
        files_by_name.setdefault(name, set()).add(file)
    dup_names = sorted(n for n, files in files_by_name.items() if len(files) >= 2)
    pairs, capped = [], []
    if dup_names:
        conditions, args = [], list(path_args)
        if path_where:
            conditions.append(path_where)
        conditions.append("name IN (%s)" % ",".join("?" * len(dup_names)))
        args += dup_names
        rows = con.execute(
            "SELECT id, file, name, qual, kind, start, end, body FROM sym WHERE "
            + " AND ".join(conditions) + " ORDER BY name, file, start", args).fetchall()
        by_name = {}
        for row in rows:
            by_name.setdefault(row[2], []).append(row)
        for name, group in by_name.items():
            if len(group) > config.DUPES_MAX_PER_NAME:
                capped.append((name, len(group)))
                group = group[:config.DUPES_MAX_PER_NAME]
            for i in range(len(group)):
                for j in range(i + 1, len(group)):
                    a, b = group[i], group[j]
                    if a[1] == b[1]:
                        continue  # same file: an overload or a parse artifact, not a copy
                    sim = _dupe_sim(_dupe_normalize(a[7]), _dupe_normalize(b[7]), min_sim)
                    if sim >= min_sim:
                        pairs.append({"sim": round(sim, 3), "name": name,
                                      "a": _dupe_endpoint(a), "b": _dupe_endpoint(b)})
    kept, skipped = [], 0
    for pair in pairs:
        a_test = config.is_test_path(pair["a"]["file"])
        b_test = config.is_test_path(pair["b"]["file"])
        if scope == "source":
            ok = not a_test and not b_test
        elif scope == "tests":
            ok = a_test and b_test
        else:
            ok = True
        if ok:
            kept.append(pair)
        else:
            skipped += 1
    kept.sort(key=lambda p: (-p["sim"], p["name"]))
    return {"pairs": kept[:limit], "total": len(kept), "skipped": skipped,
            "threshold": min_sim, "scope": scope, "capped": capped}


def file_map(con, path_filter=None, limit=40):
    sql = "SELECT path, lang, lines, summary FROM file"
    args = []
    if path_filter:
        pattern, escape = like_contains(path_filter)
        sql += " WHERE path LIKE ? ESCAPE ?"
        args.extend((pattern, escape))
    sql += " ORDER BY path LIMIT ?"
    args.append(limit)
    rows = con.execute(sql, args).fetchall()
    return _annotate(con, [
        {"path": r[0], "lang": r[1], "lines": r[2], "summary": r[3]}
        for r in rows], key="path")


def _db_main_path(con):
    """Absolute path of the opened main database, or None for :memory:."""
    for _seq, name, path in con.execute("PRAGMA database_list"):
        if name == "main":
            return os.path.abspath(path) if path else None
    return None


def _file_size(path):
    if not path:
        return 0
    try:
        return os.path.getsize(path)
    except OSError:
        return 0


def _unindexed_files(con, root):
    indexed = {path for (path,) in con.execute("SELECT path FROM file")}
    live = {codeindex.rel(path, root) for path in codeindex.iter_code(root)}
    return sorted(live - indexed)


def _vector_mode(con, vecs):
    """cached | streaming | off: the scan shape for the current vector table."""
    if not vecs:
        return "off"
    (width,) = con.execute("SELECT length(emb) FROM sym_vec LIMIT 1").fetchone()
    if vecs * ((width or 0) // 4) > config.VEC_CACHE_FLOATS:
        return "streaming"
    return "cached"


def stats(con, freshness=True, deep=False):
    facts = con.execute("SELECT COUNT(*) FROM fact").fetchone()[0]
    syms = con.execute("SELECT COUNT(*) FROM sym").fetchone()[0]
    vecs = con.execute("SELECT COUNT(*) FROM sym_vec").fetchone()[0]
    files = con.execute("SELECT COUNT(*) FROM file").fetchone()[0]
    calls = con.execute("SELECT COUNT(*) FROM call").fetchone()[0]
    by_lang = con.execute(
        "SELECT lang, COUNT(*) FROM file GROUP BY lang ORDER BY 2 DESC").fetchall()
    root = db.meta_get(con, "root")
    db_path = _db_main_path(con)
    if freshness:
        counts = fresh.summarize(con, root)
    else:
        counts = {"staleFiles": None, "missingFiles": None}
    unindexed = _unindexed_files(con, root) if deep and root else None
    oldest, newest = con.execute(
        "SELECT MIN(indexed_at), MAX(indexed_at) FROM file").fetchone()
    # P11: an in-flight run is visible to every process through its meta key;
    # a dead pid makes the key stale (indexing: null), the data stays for forensics.
    prog, live = codeindex.progress_read(con)
    return {"facts": facts, "symbols": syms, "files": files, "calls": calls,
            "languages": {lang: n for lang, n in by_lang},
            # coverage, not availability: the model can be installed while the
            # index still holds symbols without a vector
            "embedded": db.meta_get(con, "embedded") == "1",
            "vector_symbols": vecs, "vector_total": syms,
            "vector_coverage": "%d/%d" % (vecs, syms),
            # P2.3: which scan shape the current index size implies — the cached
            # matrix, bounded streaming chunks, or nothing to scan at all
            "vectorMode": _vector_mode(con, vecs),
            # P10: the execution provider the model actually uses (None until
            # the first embed of this process) — "did this index run on GPU?"
            "embedProvider": embed.provider(),
            # P15: device mode + ephemeral VRAM window state (None outside
            # ephemeral mode; idle|loaded|degraded) — "is VRAM serving
            # indexing right now, or is the model at rest?"
            "embedMode": embed.mode(),
            "embedGpu": embed.gpu_status(),
            # P17: the shared daemon's state (None outside daemon mode)
            "embedDaemon": embed.daemon_status(),
            # P11: run observability — the progress dict while a run is live
            # (null when idle or the run died), its elapsed seconds, and the
            # last recorded background-run error (null when none)
            "indexing": prog if live else None,
            "indexingElapsedS": codeindex.progress_elapsed_s(prog) if live else None,
            "indexError": codeindex.error_read(con),
            "root": root,
            "dbPath": db_path,
            "dbBytes": _file_size(db_path),
            "walBytes": _file_size(db_path + "-wal") if db_path else 0,
            "shmBytes": _file_size(db_path + "-shm") if db_path else 0,
            "indexHead": db.meta_get(con, "index_head"),
            "indexHeadTime": db.meta_get(con, "index_head_time"),
            "oldestIndexedAt": oldest,
            "newestIndexedAt": newest,
            "staleFiles": counts["staleFiles"],
            "missingFiles": counts["missingFiles"],
            "unindexedFiles": len(unindexed) if unindexed is not None else None,
            "unindexedPaths": (unindexed[:UNINDEXED_PATHS_MAX]
                               if unindexed is not None else None)}


def stats_warnings(st):
    """Actionable index warnings shared by the MCP text and the CLI."""
    warnings = []
    if st["symbols"] > config.ANN_WARN:
        # P2.3: name the actual scan shape so the warning points at the real
        # escape hatches instead of a generic "brute-force" scare.
        how = ("streams the vector table in bounded chunks"
               if st.get("vectorMode") == "streaming"
               else "scans a cached vector matrix")
        warnings.append("warning: %d symbols; meaning search %s (no ANN index); "
                        "exact-token queries and fast mode never scan — narrow "
                        "with lang/glob, or use text_search" % (st["symbols"], how))
    if st["vector_symbols"] != st["vector_total"]:
        warnings.append("warning: %s of %s symbols have no vector, so they are "
                        "invisible to meaning search; run index_rebuild with "
                        "embeddings available"
                        % (st["vector_symbols"], st["vector_total"]))
    return warnings
