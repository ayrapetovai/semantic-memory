r"""semantic-memory MCP server: stdio, JSON-RPC, no external dependencies.

The harness connects to it as an MCP stdio server: command — the python from
semantic-memory\.venv, args — the path to run_mcp.py. The code root is the process
working directory (the harness session cwd); the index is built lazily on the first
request and kept in the XDG cache per root (config.index_dir).

Answers are text for an LLM to read: `file:lines` + signature and doc, with the
symbol body only on request, not JSON fragments.
"""

import json
import os
import re
import sys
import threading

from . import codeindex, codeparse_ts, config, db, embed, facts, freshness, search, textsearch

PROTOCOL = "2024-11-05"
SERVER = {"name": "semantic-memory", "version": "1.0.0"}

# Read tools answer the same data twice: rendered text is what an LLM reads, and
# "json" hands the same answer to code. Write tools stay text-only.
_FORMAT = {"type": "string", "enum": ["text", "json"], "default": "text",
           "description": "\"json\" returns the structured answer instead of text."}

TOOLS = [
    {"name": "code_search",
     "description": "Hybrid search over project code: exact tokens + semantics. "
                    "Returns symbols (functions, classes, methods) with file and "
                    "line numbers. Use it first when you need to find where a "
                    "function or mechanism is implemented, by name, behavior or "
                    "paraphrase. Not for exact literals, regexes or config keys: "
                    "use text_search for those and for any non-code file, since "
                    "only source files are indexed. Test/bench/fixture hits are "
                    "deprioritized by default; scope and glob narrow the search.",
     "inputSchema": {"type": "object", "properties": {
         "query": {"type": "string", "description": "Query: a name, part of a name, or a description of the mechanism."},
         "k": {"type": "integer", "description": "Number of results, defaults to 8."},
         "lang": {"type": "string", "description": "Filter by language: python, javascript, go..."},
         "path": {"type": "string", "description": "Filter by path substring."},
         "scope": {"type": "string", "enum": ["all", "source", "tests"],
                   "description": "Path scope: 'all' (default) keeps test/bench/fixture "
                                  "hits but deprioritizes them in ranking; 'source' "
                                  "excludes them; 'tests' searches only them."},
         "glob": {"type": "string",
                  "description": "Only symbols whose root-relative path matches: '*' does "
                                 "not cross '/', '**' does; '*.py' matches at any depth."},
         "excludeGlob": {"type": "string",
                         "description": "Exclude symbols whose path matches the same glob syntax."},
         "dedupe": {"type": "boolean",
                    "description": "Collapse hits sharing a symbol name to the best one "
                                   "(default true), so an implementation outranks a same-named "
                                   "test helper; false keeps every match."},
         "minSim": {"type": "number", "description": "Minimum vector similarity for hits "
                   "found by meaning only; exact-token hits are never filtered."},
         "useEmbed": {"type": "boolean", "description": "Search with vectors when exact "
                   "tokens cannot fill the answer (default true); false searches exact "
                   "tokens only, like --no-embed in the CLI."},
         "fast": {"type": "boolean", "description": "Fast exact-token mode: bm25 lexical "
                   "ranking only, no vectors and no model inference (default false). The "
                   "default path already skips vectors when exact tokens fill the answer."},
         "compact": {"type": "boolean", "description": "One line per hit: file:lines "
                   "qual [kind] via=...; default false. Suppresses previews."},
         "previewLines": {"type": "integer", "description": "Show the first N source "
                   "lines (1-12) of the top hits; off by default to keep answers "
                   "compact. Stale files preview the indexed snapshot."},
         "previewTopN": {"type": "integer", "description": "Preview how many top "
                   "hits, 1-3 (default 1); requires previewLines."},
         "format": _FORMAT},
         "required": ["query"]}},
    {"name": "text_search",
     "description": "Literal or regex text search over live project files — not the "
                    "symbol index — with file:line output and optional context lines. "
                    "Use it for exact strings, config keys, comments, regexes and files "
                    "code search does not cover (.md, .yaml, .toml). Literal by default, "
                    "case-insensitive; .gitignore'd files are skipped; hidden files and "
                    "dot-directories need includeHidden: true.",
     "inputSchema": {"type": "object", "properties": {
         "pattern": {"type": "string",
                     "description": "Text to find: literal by default, a regex with regex: true."},
         "literal": {"type": "boolean",
                     "description": "Match the pattern as literal text (the default)."},
         "regex": {"type": "boolean",
                   "description": "Compile the pattern as a regex; cannot combine with literal."},
         "path": {"type": "string",
                  "description": "Search only under this directory or file, inside the project root."},
         "glob": {"type": "string",
                  "description": "Only files whose root-relative path matches: '*' does not cross "
                                 "'/', '**' does; '*.yml' matches at any depth."},
         "contextLines": {"type": "integer",
                          "description": "Lines of context before and after each match, up to 20."},
         "maxMatches": {"type": "integer",
                        "description": "Stop after this many matches, default 100; the answer "
                                       "is bounded, not exhaustive."},
         "maxBytes": {"type": "integer",
                      "description": "Skip files larger than this many bytes, default 1000000."},
         "includeHidden": {"type": "boolean",
                           "description": "Also search dot-directories and dot-files, except .git "
                                          "(default false)."},
         "caseSensitive": {"type": "boolean",
                           "description": "Respect case (default false)."},
         "format": _FORMAT},
         "required": ["pattern"]}},
    {"name": "batch",
     "description": "Run up to 8 tool calls in one request under a shared output "
                    "budget. Each call reports its own errors; batch cannot be nested.",
     "inputSchema": {"type": "object", "properties": {
         "calls": {"type": "array", "items": {
             "type": "object", "properties": {
                 "name": {"type": "string", "description": "Tool name."},
                 "arguments": {"type": "object", "description": "Arguments for that tool."}},
             "required": ["name"]}},
         "maxResultChars": {"type": "integer",
                            "description": "Shared output budget, default 20000."},
         "format": _FORMAT},
         "required": ["calls"]}},
    {"name": "recall",
     "description": "Search project memory and code in one call: facts (memory/*.md) "
                    "and code symbols are ranked separately and returned as separate "
                    "sections, so \"where is it and why did we decide this?\" is one "
                    "round trip. A fact never enters the code ranking. For exact "
                    "literals, regexes and config keys use text_search.",
     "inputSchema": {"type": "object", "properties": {
         "query": {"type": "string", "description": "Query."},
         "k": {"type": "integer",
               "description": "Results per section, default 5."},
         "topic": {"type": "string",
                   "description": "Limit facts to one topic (the facts side only)."},
         "excludeTopics": {"type": "array", "items": {"type": "string"},
                           "description": "Fact topics to omit (for example chat, state)."},
         "minSim": {"type": "number",
                    "description": "Minimum vector similarity for vector-only hits."},
         "useEmbed": {"type": "boolean",
                      "description": "Search with vectors (default true); false searches "
                                     "exact tokens only."},
         "format": _FORMAT},
         "required": ["query"]}},
    {"name": "decisions_for",
     "description": "The decisions that govern a file or symbol: memory bullets "
                    "whose links resolve to it, or that name its path or qual. "
                    "The behavioral-sanity query: what did this project decide "
                    "about this code? Not general fact search: use facts_search "
                    "for a topic, recall for memory and code in one call. "
                    "Superseded and archived bullets never govern; an ungoverned "
                    "file is a real answer, not an error.",
     "inputSchema": {"type": "object", "properties": {
         "path": {"type": "string",
                  "description": "Project-relative path as the index reports it "
                                 "(src/service.py); non-code files govern too."},
         "symbol": {"type": "string",
                    "description": "Symbol name or qual (Class.method), resolved "
                                   "like the symbol tool."},
         "k": {"type": "integer",
               "description": "Maximum decisions returned, default 10, max 50."},
         "format": _FORMAT}}},
    {"name": "review_brief",
     "description": "Per-file review brief: for each touched file, the symbols "
                    "it defines with signatures, their callers split tests vs "
                    "source, the recorded decisions governing it, and index "
                    "freshness — a reviewer's checklist in one call. Pass the "
                    "paths you touched (from git); diff parsing is not done "
                    "here. Bounded to 10 paths per call. For file contents use "
                    "file_read; for behavior search use code_search.",
     "inputSchema": {"type": "object", "properties": {
         "paths": {"type": "array", "items": {"type": "string"},
                   "description": "Project-relative paths of the touched files, "
                                  "as the index reports them; max 10 per call."},
         "format": _FORMAT},
         "required": ["paths"]}},
    {"name": "symbol",
     "description": "Symbol by name or qual (Class.method). Header, signature and "
                    "doc by default; request the body to read it in full.",
     "inputSchema": {"type": "object", "properties": {
         "name": {"type": "string", "description": "Symbol name or Class.method."},
         "body": {"oneOf": [{"type": "boolean"}, {"type": "string", "enum": ["full"]}],
                  "description": "true or 'full' includes the indexed body; default false."},
         "maxLines": {"type": "integer",
                      "description": "Cap body lines here; shares a per-call global budget."},
         "lines": {"type": "array", "items": {"type": "integer"},
                   "minItems": 2, "maxItems": 2,
                   "description": "Absolute file line range [start, end], clamped to the symbol."},
         "path": {"type": "string", "description": "Filter by path substring (literal)."},
         "format": _FORMAT},
         "required": ["name"]}},
    {"name": "callers",
     "description": "Who calls the symbol — the list of symbols that use it.",
     "inputSchema": {"type": "object", "properties": {
         "name": {"type": "string", "description": "Name of the called symbol."},
         "format": _FORMAT},
         "required": ["name"]}},
    {"name": "callees",
     "description": "What the symbol calls — call targets with file:line and kind.",
     "inputSchema": {"type": "object", "properties": {
         "name": {"type": "string", "description": "Symbol name."},
         "format": _FORMAT},
         "required": ["name"]}},
    {"name": "references",
     "description": "Where indexed references to the symbol appear (file:line), "
                    "including uses outside calls. This is symbol-reference search "
                    "over the index, not text search: for arbitrary text occurrences "
                    "use text_search.",
     "inputSchema": {"type": "object", "properties": {
         "name": {"type": "string", "description": "Function, class or method name."},
         "format": _FORMAT},
         "required": ["name"]}},
    {"name": "file_outline",
     "description": "File map: symbols of an indexed file in order with line ranges "
                    "and signatures. Files the index does not cover (non-source, "
                    "hidden or excluded) may return no outline; use file_read or "
                    "text_search for them.",
     "inputSchema": {"type": "object", "properties": {
         "path": {"type": "string", "description": "Path of the file relative to the project root."},
         "format": _FORMAT},
         "required": ["path"]}},
    {"name": "file_read",
     "description": "Read a slice of a file with line numbers (up to 200 lines per call).",
     "inputSchema": {"type": "object", "properties": {
         "path": {"type": "string", "description": "Path of the file relative to the project root."},
         "offset": {"type": "integer", "description": "First line, 1-based."},
         "limit": {"type": "integer", "description": "Number of lines, defaults to 120."},
         "format": _FORMAT},
         "required": ["path"]}},
    {"name": "project_map",
     "description": "List of indexed files with a summary: language, line count, "
                    "symbols, imports. Use it to see the project structure before "
                    "editing code. Indexed files only: hidden and unsupported files "
                    "are omitted; text_search covers the whole tree.",
     "inputSchema": {"type": "object", "properties": {
         "path": {"type": "string", "description": "Filter by path substring."},
         "limit": {"type": "integer", "description": "Number of files, defaults to 40."},
         "format": _FORMAT}}},
    {"name": "topics_list",
     "description": "Topics of project memory: the names of the memory/<topic>.md files. "
                    "Pass one of these to facts_search or facts_list; facts_add creates "
                    "a new topic when the name is unknown.",
     "inputSchema": {"type": "object", "properties": {
         "counts": {"type": "boolean",
                    "description": "Show how many facts each topic holds (default true)."},
         "format": _FORMAT}}},
    {"name": "facts_list",
     "description": "List facts by topic in file order — no relevance ranking, so it "
                    "answers \"what does this topic hold\" when a search finds nothing. "
                    "Archived and superseded bullets are kept for history and are not "
                    "searchable, so they appear only with includeArchive.",
     "inputSchema": {"type": "object", "properties": {
         "topics": {"type": "array", "items": {"type": "string"},
                    "description": "Topics to list; omit for all of them."},
         "limit": {"type": "integer", "description": "Maximum bullets, default 50."},
         "includeArchive": {"type": "boolean",
                            "description": "Also show archived and superseded bullets."},
         "format": _FORMAT}}},
    {"name": "facts_search",
     "description": "Search over project memory (memory/*.md): decisions, conventions, "
                    "notes about code. One bullet = one fact. Relevant-to-the-query "
                    "results only; use excludeTopics to drop a noisy topic. A hit that "
                    "names a file or a Class.method carries links to the files and "
                    "symbols it names.",
     "inputSchema": {"type": "object", "properties": {
         "query": {"type": "string", "description": "Query."},
         "topic": {"type": "string", "description": "Topic: the name of memory/<topic>.md."},
         "k": {"type": "integer", "description": "Number of results, defaults to 5."},
         "excludeTopics": {"type": "array", "items": {"type": "string"},
                           "description": "Topics to omit (for example chat, state)."},
         "minSim": {"type": "number",
                    "description": "Minimum vector similarity for vector-only hits."},
         "useEmbed": {"type": "boolean",
                    "description": "Search with vectors (default true); false searches "
                    "exact tokens only, like --no-embed in the CLI."},
         "format": _FORMAT},
         "required": ["query"]}},
    {"name": "facts_add",
     "description": "Write a durable decision or convention into project memory. One "
                    "bullet = one fact, so state one thing. The topic becomes "
                    "memory/<topic>.md and an unknown topic is created automatically; an "
                    "(YYYY-MM-DD) prefix is added when absent; a duplicate of an existing "
                    "bullet (same wording or a close meaning) is skipped unless force=true; "
                    "secrets are redacted best-effort. Read what a topic already holds with "
                    "topics_list and facts_list.",
     "inputSchema": {"type": "object", "properties": {
         "text": {"type": "string", "description": "Fact text: a decision or convention."},
         "topic": {"type": "string", "description": "Topic; a new topic file is created when the name is unknown."},
         "force": {"type": "boolean", "description": "Write even if a duplicate exists."}},
         "required": ["text"]}},
    {"name": "memory_lint",
     "description": "Report duplicate, near-duplicate, undated and stale facts. "
                    "apply=true removes exact duplicates (archive sections are untouched).",
     "inputSchema": {"type": "object", "properties": {
         "apply": {"type": "boolean", "description": "Remove exact duplicates."},
         "minSim": {"type": "number", "description": "Near-duplicate threshold."},
         "staleDays": {"type": "integer", "description": "Age in days for a stale fact."},
         "format": _FORMAT}}},
    {"name": "index_rebuild",
     "description": "Rebuild the code index under the project root (changed files) or "
                    "completely (force=true). Call it after a large code change, or "
                    "with a single file path to refresh just that file. Runs in the "
                    "background and returns immediately; poll index_stats for "
                    "progress. A run already in flight is not duplicated.",
     "inputSchema": {"type": "object", "properties": {
         "path": {"type": "string", "description": "File or directory for a partial rebuild."},
         "force": {"type": "boolean", "description": "Full rebuild, including embeddings."}}}},
    {"name": "index_stats",
     "description": "Index state: counts, parser mode (tree-sitter or heuristics), "
                    "vector-search mode (cached/streaming/off), database size, "
                    "stored head/time, embedding provider, in-flight rebuild "
                    "progress (indexing/indexingElapsedS), and optional "
                    "freshness/deep checks. Use it to check index freshness "
                    "before trusting symbol results.",
     "inputSchema": {"type": "object", "properties": {
         "freshness": {"type": "boolean", "default": True,
                       "description": "Check indexed files for stale or missing changes "
                                      "(default true)."},
         "deep": {"type": "boolean", "default": False,
                  "description": "Walk the tree for files not in the index (default false)."},
         "format": _FORMAT}}},
    {"name": "code_dupes",
     "description": "Cross-file copy-paste candidates: symbols sharing a name with "
                    "similar bodies. A shared name alone is not a dupe; the "
                    "normalized-body similarity gate (minSim, default 0.60) "
                    "separates a real copy from a same-named-but-different "
                    "function. Returns candidates for review, not verdicts — "
                    "debt vs by-design is the caller's judgement. scope follows "
                    "code_search's rules; test boilerplate is excluded by default.",
     "inputSchema": {"type": "object", "properties": {
         "scope": {"type": "string", "enum": ["all", "source", "tests"],
                   "default": "source",
                   "description": "Path scope: 'source' (default) keeps source-source "
                                  "pairs, 'tests' only test pairs, 'all' keeps both."},
         "minSim": {"type": "number",
                    "description": "Body similarity gate (0-1); defaults to "
                                   "SEMANTIC_MEMORY_CODE_DUPE_SIM (0.60)."},
         "path": {"type": "string", "description": "Filter by path substring."},
         "k": {"type": "integer",
               "description": "Maximum pairs to return; defaults to 40."},
         "format": _FORMAT}}},
]


def root():
    """The code root is the process working directory (the harness session cwd)."""
    return os.getcwd()


def open_db(scan_code=True):
    """Index for the current root (the process cwd) under the resolved index path.

    `scan_code=False` skips the sha256 walk when the caller only needs facts
    (the bridge calls it for recall/add/stats; the plugin reindexes after edits).
    """
    rt = root()
    con = db.connect(config.db_path(rt))
    if db.meta_get(con, "root") != rt:
        codeindex.reset_code(con)
    if scan_code:
        codeindex.index_root(con, rt)
    facts.rebuild_facts(con)  # incremental: embeddings only for changed topics
    return con


def _symbol_location(s):
    """Common `file:lines  qual [kind]` prefix for full and compact output."""
    return "%s:%d-%d  %s [%s]" % (
        s["file"], s["start"], s["end"], s["qual"], s["kind"])


def _fmt_symbol(s):
    head = _symbol_location(s)
    if s.get("via"):
        sim = " sim=%.2f" % s["sim"] if s.get("sim") is not None else ""
        head += " via=%s%s" % (s["via"], sim)
    head += freshness.marker(s.get("freshness"))
    doc = (s.get("doc") or "").strip().replace("\n", " ")[:160]
    sig = (s.get("sig") or "").strip()[:200]
    return "%s\n    %s%s" % (head, sig, ("\n    doc: " + doc) if doc else "")


def _fmt_symbol_compact(s):
    """One line per hit: location, name, kind, provenance and freshness."""
    head = _symbol_location(s)
    if s.get("via"):
        head += " via=%s" % s["via"]
    return head + freshness.marker(s.get("freshness"))


def _norm_path(path):
    """Path argument → relative form with "/": Windows separators and the absolute root."""
    p = str(path).replace("\\", "/")
    base = root().replace("\\", "/").rstrip("/") + "/"
    if p.lower().startswith(base.lower()):
        p = p[len(base):]
    return p


def _fmt_miss(con, name):
    """A symbol miss that separates a typo from an unindexed/stale file."""
    name = str(name or "").strip()
    lines = ["Symbol %r is not in the index." % name]
    candidates = search.symbol_candidates(con, name, 5) if name else []
    if candidates:
        lines.append("Nearest indexed symbols:")
        for c in candidates:
            lines.append("  %s  (%s:%d, score %.2f)" % (
                c["qual"], c["file"], c["start"], c["score"]))
    likely = codeindex.live_name_candidates(con, root(), name, limit=3) if name else []
    if likely:
        lines.append("Likely unindexed or stale file(s):")
        for path in likely:
            lines.append("  " + path)
        lines.append("Reindex with: index_rebuild(path=%r)" % likely[0])
    if not candidates and not likely:
        lines.append("No indexed or on-disk source under the project root defines %r."
                     % name)
    return "\n".join(lines)


def _number_line(n, text):
    return "    %4d | %s" % (n, text)


def _topic_hint(con, args):
    """Runtime topic discovery for a facts miss: a bounded list plus the next call.

    Topics are file state, not schema, so they are surfaced here instead of baked into
    the static tool description. `topic` and `excludeTopics` shape which names appear.
    """
    exclude = {str(t) for t in (args.get("excludeTopics") or [])}
    topic = args.get("topic")
    counts = facts.topic_counts()
    names = [t for t in facts.known_topics(con)
             if t not in exclude and t != topic and counts.get(t)]
    lines = []
    if topic:
        held = counts.get(topic, 0)
        lines.append("Topic %r holds %d fact(s)." % (topic, held))
    shown = names[:10]
    if shown:
        more = len(names) - len(shown)
        suffix = " (+%d more)" % more if more else ""
        lines.append("Known topics: %s%s" % (", ".join(shown), suffix))
    elif not topic:
        lines.append("No memory topics yet: facts_add writes one into memory/<topic>.md.")
    first = topic if counts.get(topic) else (shown[0] if shown else None)
    example = 'facts_list(topics=["%s"])' % first if first else "facts_list()"
    lines.append("Try %s or facts_add to record a new fact." % example)
    return "\n".join(lines)


def _symbol_rows(s, body, lo, hi, cache):
    """Absolute lines [lo, hi] as (number, text) pairs, live when fresh, snapshot otherwise.

    A stale file is never read for line ranges: current on-disk text must not be
    presented as indexed truth. Fresh reads are cached per path within one call.
    """
    lo = max(s["start"], min(lo, hi))
    hi = min(s["end"], max(lo, hi))
    state = s.get("freshness") or {}
    fresh = state.get("stale") is False and state.get("indexed") is True
    file_lines = None
    if fresh:
        rel = s.get("file") or ""
        if rel not in cache:
            full = config.safe_path(root(), rel)
            cache[rel] = None
            if full:
                try:
                    with open(full, "r", encoding="utf-8", errors="replace") as f:
                        cache[rel] = f.read().splitlines()
                except OSError:
                    pass
        file_lines = cache[rel]
    if file_lines is not None:
        return [(n, file_lines[n - 1])
                for n in range(lo, hi + 1) if 1 <= n <= len(file_lines)], False
    snapshot = (body or {}).get("body", "").splitlines()
    start = s["start"]
    return [(n, snapshot[n - start])
            for n in range(lo, hi + 1) if 0 <= n - start < len(snapshot)], True


def _symbol_block(con, s, args, budget, cache):
    """Body or line range for one match as data, or None when nothing was asked for.

    `kind` is "range" (a line slice, live when the file is fresh and from the
    indexed snapshot otherwise) or "body" (the capped body text); `used` is the
    lines it takes from the per-call budget shared across symbol bodies.
    """
    try:
        max_lines = int(args["maxLines"]) if args.get("maxLines") else None
    except (TypeError, ValueError):
        max_lines = None
    room = budget if max_lines is None else min(max_lines, budget)
    lines_arg = args.get("lines")
    body_arg = args.get("body", False)
    want_body = body_arg is True or body_arg == "full"
    if (not want_body and lines_arg is None) or room <= 0:
        return None
    body = search.symbol_body(con, s["id"])
    if not body:
        return None
    if isinstance(lines_arg, (list, tuple)) and len(lines_arg) == 2:
        try:
            lo, hi = int(lines_arg[0]), int(lines_arg[1])
        except (TypeError, ValueError):
            lo, hi = s["start"], s["end"]
        lo = max(lo, s["start"])
        hi = min(min(hi, s["end"]), lo + room - 1)
        rows, snapshot = _symbol_rows(s, body, lo, hi, cache)
        return {"kind": "range", "from": lo, "to": hi, "snapshot": snapshot,
                "note": freshness.snapshot_note(body.get("freshness"))
                        if snapshot else None,
                "reindex": s["file"] if snapshot else None,
                "lines": [{"n": n, "text": t} for n, t in rows],
                "used": len(rows)}
    body_lines = body["body"].splitlines()[:room]
    return {"kind": "body", "start": s["start"],
            "note": freshness.snapshot_note(body.get("freshness")),
            "text": "\n".join(body_lines), "used": len(body_lines)}


def _symbol_body_text(block):
    """One body block rendered from its data: label, numbered lines, reindex hint."""
    if block["kind"] == "range":
        if block["snapshot"]:
            label = "    body [snapshot] (%s):" % (block["note"] or "indexed snapshot")
        else:
            label = "    lines %d-%d:" % (block["from"], block["to"])
        out = [label]
        out += [_number_line(row["n"], row["text"]) for row in block["lines"]]
        if block["reindex"]:
            out.append("    Reindex with: index_rebuild(path=%r)" % block["reindex"])
        return out
    label = "    body (%s):" % block["note"] if block["note"] else "    body:"
    return [label + "\n" + _numbered(block["text"], block["start"])]


def _code_preview_args(args, compact):
    """code_search preview request as (lines, topN), an error string, or None.

    Previews are bounded (1-12 lines over the top 1-3 hits) and `compact`
    suppresses them; bad values are rejected, never silently ignored.
    """
    if compact:
        return None
    lines_raw = args.get("previewLines")
    top_raw = args.get("previewTopN")
    if lines_raw is None and top_raw is None:
        return None
    try:
        lines = int(lines_raw) if lines_raw is not None else None
        top = int(top_raw) if top_raw is not None else 1
    except (TypeError, ValueError):
        return "previewLines and previewTopN must be integers."
    if top_raw is not None and not 1 <= top <= config.CODE_PREVIEW_MAX_TOP:
        return "previewTopN must be between 1 and %d." % config.CODE_PREVIEW_MAX_TOP
    if lines_raw is not None and not 1 <= lines <= config.CODE_PREVIEW_MAX_LINES:
        return "previewLines must be between 1 and %d." % config.CODE_PREVIEW_MAX_LINES
    if lines is None:
        return ("previewTopN only shapes previews: "
                "pass previewLines to enable them.")
    return lines, top


def _hit_preview(con, s, lines_n, cache):
    """First `lines_n` lines of one hit: live when fresh, snapshot when stale."""
    body = search.symbol_body(con, s["id"])
    if not body:
        return None
    rows, snapshot = _symbol_rows(s, body, s["start"],
                                  s["start"] + lines_n - 1, cache)
    if not rows:
        return None
    return {"start": rows[0][0], "end": rows[-1][0], "snapshot": snapshot,
            "note": freshness.snapshot_note(body.get("freshness")) if snapshot else None,
            "lines": [{"n": n, "text": t} for n, t in rows]}


def _preview_text(block):
    """One preview block rendered from its data: labelled line range + source."""
    if block["snapshot"]:
        label = "    preview [snapshot] (%s):" % (block["note"] or "indexed snapshot")
    else:
        label = "    preview (lines %d-%d):" % (block["start"], block["end"])
    return [label] + [_number_line(row["n"], row["text"]) for row in block["lines"]]


def _normalize_args(args):
    """Return (args copy, error): validate any path before a tool runs."""
    out = dict(args or {})
    if out.get("path"):
        p = _norm_path(out["path"])
        # the filter is a LIKE pattern, but it must still name a path inside the
        # root: `..` and absolute paths outside it leak file names from elsewhere
        if config.safe_path(root(), p) is None:
            return out, "path escapes the project root: %r" % out["path"]
        out["path"] = p
    return out, None


class ToolResult:
    """One tool's answer: structured `data`, and `text` rendered from that data.

    Text is what an LLM reads by default; `format: "json"` renders the same data
    instead, so the two views of a tool cannot drift apart.
    """

    def __init__(self, data, text):
        self.data = data
        self.text = text

    def render(self, fmt=None):
        if fmt == "json":
            return json.dumps(self.data, sort_keys=True, ensure_ascii=False)
        return self.text


# P3.4 (F4): module-level constants are assignments, not symbols, so an
# ALL_CAPS key probe ("SEMANTIC_MEMORY_VEC_STREAM_ROWS") can return the
# related functions without ever carrying the key itself. When the queried key
# is absent from every hit, one bounded line closes the bootstrap chain:
# memory supplies the name, text_search pins its location.
_CAPS_TOKEN_RE = re.compile(r"[A-Z][A-Z0-9_]{3,}")
_EXACT_KEY_HINT = ("exact keys/identifiers live outside the symbol index — "
                   "use text_search")


def _exact_key_hint(query, hits):
    """The pointer text when no hit carries a queried ALL_CAPS token.

    Fires only when the query contains an ALL_CAPS identifier token (4+ chars)
    and none of the hits' caller-visible text (qual, sig, doc, path) contains
    any of them, matched case-sensitively: an exact key is case-exact. Empty
    results keep their own message and never reach this.
    """
    tokens = _CAPS_TOKEN_RE.findall(query)
    if not tokens:
        return None
    for s in hits:
        text = "%s\n%s\n%s\n%s" % (s.get("qual") or "", s.get("sig") or "",
                                   s.get("doc") or "", s.get("file") or "")
        if any(t in text for t in tokens):
            return None
    return _EXACT_KEY_HINT


def _index_stale_note(con):
    """Index-level staleness note for the read paths (P11 decision 3).

    The per-hit lines from freshness.stale_report only cover files that were
    hit; this counts the whole index so a search whose hits happen to be
    fresh still tells the model the index has drifted. Soft by design: the
    note never turns into an error — stale results beat no results, and the
    model decides whether to rebuild.
    """
    rt = root()
    if not rt:
        return None
    counts = freshness.summarize(con, rt)
    n = (counts.get("staleFiles") or 0) + (counts.get("missingFiles") or 0)
    if n <= 0:
        return None
    return ("index: %d stale file%s — consider index_rebuild() to refresh"
            % (n, "" if n == 1 else "s"))


def _h_code_search(con, args):
    query = args.get("query", "")
    preview = _code_preview_args(args, bool(args.get("compact")))
    if isinstance(preview, str):
        return ToolResult({"query": query, "hits": [], "message": preview}, preview)
    min_sim = args.get("minSim")
    use_embed = bool(args.get("useEmbed", True))
    fast = bool(args.get("fast"))
    scope = args.get("scope") or "all"
    if scope not in ("all", "source", "tests"):
        msg = "scope must be one of: all, source, tests (got %r)" % scope
        return ToolResult({"query": query, "hits": [], "message": msg}, msg)
    hits = search.search_symbols(con, query, int(args.get("k") or 8),
                                 args.get("lang"), args.get("path"),
                                 use_embed=use_embed, fast=fast, min_sim=min_sim,
                                 scope=scope, glob=args.get("glob"),
                                 exclude_glob=args.get("excludeGlob"),
                                 dedupe=bool(args.get("dedupe", True)))
    if not hits:
        # without vectors nothing was filtered, so the floor is not the reason
        hint = " %s: use grep --hidden for the rest." % config.dot_dirs_note()
        if not embed.available() or not use_embed or fast:
            msg = ("No symbols match the query on exact tokens. Rephrase it, "
                   "narrow with `path`, or use `symbol` with an exact name."
                   + hint)
        else:
            msg = ("No symbols match the query above the relevance floor. "
                   "Rephrase it, narrow with `path`, or use `symbol` with an exact "
                   "name." + hint)
        return ToolResult({"query": query, "hits": [], "message": msg}, msg)
    previews = {}
    if preview:
        lines_n, top_n = preview
        cache = {}
        for i, s in enumerate(hits[:top_n]):
            block = _hit_preview(con, s, lines_n, cache)
            if block:
                s["preview"] = block  # the JSON view carries the same data
                previews[i] = block
    compact = bool(args.get("compact"))
    parts = ["Symbols found:"]
    for i, s in enumerate(hits):
        parts.append(_fmt_symbol_compact(s) if compact else _fmt_symbol(s))
        if i in previews:
            parts.extend(_preview_text(previews[i]))
    stale_lines, stale = freshness.stale_report(
        [s.get("freshness") for s in hits])
    parts.extend(stale_lines)
    data = {"query": query, "hits": hits, "stale": stale}
    note = _index_stale_note(con)
    if note:
        parts.append(note)
        data["indexNote"] = note
    hint = _exact_key_hint(query, hits)
    if hint:
        parts.append(hint)
        data["hint"] = hint  # the JSON view carries the same pointer
    return ToolResult(data, "\n".join(parts))


def _text_search_text(result):
    """file:line matches with ripgrep-style context (`NN-` lines, `--` blocks)."""
    matches = result["matches"]
    if not matches:
        return ("No matches for %r in live files.\n"
                "Hints: literal is the default (pass regex: true for a pattern); case "
                "is ignored unless caseSensitive; .gitignore'd files are always skipped, "
                "hidden ones need includeHidden: true." % result["pattern"])
    blocks = []
    for m in matches:
        rows = ["%s:%d- %s" % (m["file"], c["n"], c["text"]) for c in m["before"]]
        rows.append("%s:%d: %s" % (m["file"], m["line"], m["text"]))
        rows += ["%s:%d- %s" % (m["file"], c["n"], c["text"]) for c in m["after"]]
        blocks.append("\n".join(rows))
    noun = "match" if result["count"] == 1 else "matches"
    fnoun = "file" if result["files"] == 1 else "files"
    summary = "%d %s in %d %s" % (result["count"], noun, result["files"], fnoun)
    if result["truncated"]:
        why = {"maxMatches": "maxMatches cap",
               "maxChars": "output character cap"}.get(result.get("stopReason"), "cap")
        summary += " [truncated: %s]" % why
    return "\n--\n".join(blocks) + "\n" + summary


def _h_text_search(con, args):
    """Live text search: the index is not touched, so it works before any index
    exists and over files code search cannot see (config keys, docs, dot-files)."""
    pattern = args.get("pattern")
    if not isinstance(pattern, str) or not pattern:
        msg = "text_search: 'pattern' is required."
        return ToolResult({"matches": [], "message": msg}, msg)
    try:
        result = textsearch.search(
            root(), pattern,
            literal=bool(args.get("literal")),
            regex=bool(args.get("regex")),
            path=args.get("path"),
            glob=args.get("glob"),
            context_lines=args.get("contextLines"),
            max_matches=args.get("maxMatches"),
            max_bytes=args.get("maxBytes"),
            include_hidden=bool(args.get("includeHidden")),
            case_sensitive=bool(args.get("caseSensitive")))
    except textsearch.TextSearchError as exc:
        msg = str(exc)
        return ToolResult({"pattern": pattern, "matches": [], "message": msg}, msg)
    return ToolResult(result, _text_search_text(result))


def _h_symbol(con, args):
    name = args.get("name", "")
    found = search.symbol_by_name(con, name, path_filter=args.get("path"))
    if not found:
        miss = _fmt_miss(con, name)
        return ToolResult({"name": name, "symbols": [], "message": miss}, miss)
    parts = []
    symbols = []
    budget = config.SYMBOL_RESULT_MAX_LINES
    cache = {}
    used_any = False
    for s in found:
        parts.append(_fmt_symbol(s))
        entry = dict(s)
        block = _symbol_block(con, s, args, budget, cache)
        if block:
            entry["body"] = block
            parts.extend(_symbol_body_text(block))
            budget -= block["used"]
            used_any = used_any or bool(block["used"])
        symbols.append(entry)
    exhausted = used_any and budget <= 0
    if exhausted:
        parts.append("    ... symbol body budget exhausted "
                     "(SEMANTIC_MEMORY_SYMBOL_RESULT_MAX_LINES=%d)" %
                     config.SYMBOL_RESULT_MAX_LINES)
    stale_lines, stale = freshness.stale_report(
        [s.get("freshness") for s in found])
    parts.extend(stale_lines)
    return ToolResult({"name": name, "symbols": symbols,
                       "budgetExhausted": exhausted, "stale": stale},
                      "\n".join(parts))


def _h_callers(con, args):
    rows = search.callers(con, args.get("name", ""))
    if not rows:
        msg = "Nothing calls %r in the index." % args.get("name")
        return ToolResult({"name": args.get("name", ""), "rows": [],
                           "message": msg}, msg)
    stale_lines, stale = freshness.stale_report(
        [r.get("freshness") for r in rows])
    body = ["Called from:"]
    body += ["  %s:%d  %s [%s]%s" % (
        r["file"], r["line"], r["qual"] or "(module)",
        r["kind"] or "module",
        freshness.marker(r.get("freshness")))
        for r in rows]
    body.extend(stale_lines)
    return ToolResult({"name": args.get("name", ""), "rows": rows,
                       "stale": stale}, "\n".join(body))


def _h_callees(con, args):
    rows = search.callees(con, args.get("name", ""))
    if not rows:
        msg = "%r makes no calls." % args.get("name")
        return ToolResult({"name": args.get("name", ""), "rows": [],
                           "message": msg}, msg)
    return ToolResult({"name": args.get("name", ""), "rows": rows},
                      "Calls:\n" + "\n".join(
                          "  %s:%d  %s%s" % (
                              r["file"], r["line"], r["callee"],
                              " [%s]" % r["kind"] if r.get("kind") else "")
                          for r in rows))


def _h_references(con, args):
    rows = search.references(con, args.get("name", ""))
    if not rows:
        msg = "%r is not referenced in indexed files." % args.get("name")
        return ToolResult({"name": args.get("name", ""), "rows": [],
                           "message": msg}, msg)
    stale_lines, stale = freshness.stale_report(
        [r.get("freshness") for r in rows])
    body = ["Used in:"]
    body += ["  %s:%d%s" % (r["file"], r["line"],
                            freshness.marker(r.get("freshness")))
             for r in rows]
    body.extend(stale_lines)
    return ToolResult({"name": args.get("name", ""), "rows": rows,
                       "stale": stale}, "\n".join(body))


def _h_file_outline(con, args):
    rp = args.get("path", "")
    rows = con.execute(
        "SELECT qual, kind, start, end, sig FROM sym WHERE file = ? "
        "ORDER BY start", (rp,)).fetchall()
    state = freshness.file_state(con, root(), rp)
    if not rows:
        # A symbol-less file can still be indexed (a facade, a
        # constants-only module): report what the index knows instead of
        # claiming a miss the file row does not support.
        row = con.execute("SELECT lines, bytes, summary FROM file "
                          "WHERE path = ?", (rp,)).fetchone()
        if row:
            msg = ("File %r is indexed but has no symbols (%d lines, %d "
                   "bytes).\nSummary: %s%s" % (rp, row[0], row[1], row[2],
                                               freshness.marker(state)))
            return ToolResult({"path": rp, "indexed": True, "symbols": [],
                               "freshness": state, "message": msg}, msg)
        msg = "File %r is not indexed: %s." % (
            rp, codeindex.not_indexed_reason(root(), rp))
        return ToolResult({"path": rp, "indexed": False, "symbols": [],
                           "freshness": state, "message": msg}, msg)
    symbols = [{"qual": qual, "kind": kind, "start": start, "end": end, "sig": sig}
               for qual, kind, start, end, sig in rows]
    stale_lines, stale = freshness.stale_report([state])
    body = ["Outline of %s%s:" % (rp, freshness.marker(state))]
    body += ["  %d-%d  %s [%s]  %s" % (
        start, end, qual, kind, (sig or "")[:120])
        for qual, kind, start, end, sig in rows]
    body.extend(stale_lines)
    return ToolResult({"path": rp, "freshness": state, "symbols": symbols,
                       "stale": stale}, "\n".join(body))


def _h_file_read(con, args):
    rp = args.get("path", "")
    full = config.safe_path(root(), rp)
    if full is None:
        msg = "path escapes the project root: %r" % rp
        return ToolResult({"path": rp, "message": msg}, msg)
    if not os.path.isfile(full):
        msg = "File %r not found." % rp
        return ToolResult({"path": rp, "message": msg}, msg)
    with open(full, "r", encoding="utf-8", errors="replace") as f:
        lines = f.read().splitlines()
    off = max(1, int(args.get("offset") or 1))
    limit = min(int(args.get("limit") or 120), 200)
    chunk = lines[off - 1:off - 1 + limit]
    return ToolResult({"path": rp, "total": len(lines), "from": off,
                       "to": off + len(chunk) - 1,
                       "lines": [{"n": off + i, "text": t}
                                 for i, t in enumerate(chunk)]},
                      "%s (%d lines, showing %d-%d)\n" % (
                          rp, len(lines), off, off + len(chunk) - 1)
                      + _numbered("\n".join(chunk), off))


def _h_project_map(con, args):
    rows = search.file_map(con, args.get("path"), int(args.get("limit") or 40))
    if not rows:
        msg = "No files in the index. Call index_rebuild."
        return ToolResult({"files": [], "message": msg}, msg)
    stale_lines, stale = freshness.stale_report(
        [r.get("freshness") for r in rows])
    body = ["Project files:"]
    body += ["  %s (%s, %d lines) — %s%s" % (
        r["path"], r["lang"], r["lines"], r["summary"],
        freshness.marker(r.get("freshness"))) for r in rows]
    body.extend(stale_lines)
    return ToolResult({"files": rows, "stale": stale}, "\n".join(body))


def _h_code_dupes(con, args):
    """Cross-file copy-paste candidates: find_dupes rendered for an LLM.

    Pure presentation over search.find_dupes — the gate, the per-name bound,
    the scope rules and determinism live there. Scope is validated here (as in
    code_search) so a bad value is a message, not a raised error. Text lines
    mirror the CLI `dupes` output; `format: "json"` returns the engine result
    (plus indexNote when the index drifted), so the views cannot drift.
    """
    scope = args.get("scope") or "source"
    if scope not in ("all", "source", "tests"):
        msg = "scope must be one of: all, source, tests (got %r)" % scope
        return ToolResult({"pairs": [], "total": 0, "message": msg}, msg)
    res = search.find_dupes(con, scope=scope, min_sim=args.get("minSim"),
                            path_filter=args.get("path"),
                            limit=int(args.get("k") or 40))
    note = _index_stale_note(con)
    if note:
        res["indexNote"] = note
    pairs = res["pairs"]
    if not pairs:
        msg = ("No same-name symbol pair reaches %.2f body similarity "
               "(scope: %s)" % (res["threshold"], res["scope"]))
        if res["skipped"]:
            msg += (" %d pair(s) set aside by scope; scope='all' shows them"
                    % res["skipped"])
        if note:
            msg += " " + note
        res["message"] = msg
        return ToolResult(res, msg)
    body = ["Dupes: %d pair(s) at >= %.2f body similarity (scope: %s)"
            % (res["total"], res["threshold"], res["scope"])]
    for p in pairs:
        body.append("  %.3f  %s" % (p["sim"], p["name"]))
        for side in (p["a"], p["b"]):
            body.append("      %s:%d-%d  %s [%s]"
                        % (side["file"], side["start"], side["end"],
                           side["qual"], side["kind"]))
    if res["skipped"]:
        body.append("  %d pair(s) set aside by scope; scope='all' shows them"
                    % res["skipped"])
    if res["total"] > len(pairs):
        body.append("  ... %d more; raise k" % (res["total"] - len(pairs)))
    for name, count in res["capped"]:
        body.append("  note: %r has %d symbols, compared the first %d"
                    % (name, count, config.DUPES_MAX_PER_NAME))
    if note:
        body.append(note)
    return ToolResult(res, "\n".join(body))


def _h_topics_list(con, args):
    counts = facts.topic_counts()
    names = [t for t in facts.known_topics(con) if counts.get(t)]
    if not names:
        msg = "No memory topics yet. facts_add writes one into memory/<topic>.md."
        return ToolResult({"topics": [], "counts": {}, "message": msg}, msg)
    show = bool(args.get("counts", True))
    return ToolResult({"topics": [{"topic": t, "facts": counts[t]} for t in names]},
                      "Topics:\n" + "\n".join(
                          "  %s (%s)" % (t, "%d %s" % (counts[t],
                                                    "fact" if counts[t] == 1 else "facts"))
                      if show else t for t in names))


def _facts_list_text(view, include):
    """The facts listing rendered from facts.list_facts() data."""
    lines = ["Facts:"]
    for r in view["rows"]:
        tag = (" [archived]" if r["archived"]
               else " [superseded %s]" % r["superseded"] if r["superseded"] else "")
        lines.append("  %s%s  %s%s" % (
            facts.fact_ref(r), tag, r["text"],
            (" (%s)" % r["added"]) if r.get("added") else ""))
    if view["truncated"]:
        lines.append("... %d more; raise limit." % view["truncated"])
    if view["hidden"] and not include:
        lines.append("%d archived/superseded bullet(s) are history and not "
                     "searchable; facts_list(includeArchive: true) shows them."
                     % view["hidden"])
    return "\n".join(lines)


def _h_facts_list(con, args):
    include = bool(args.get("includeArchive"))
    view = facts.list_facts(topics=args.get("topics"),
                            limit=int(args.get("limit") or 50),
                            include_archive=include)
    if not view["rows"]:
        requested = args.get("topics")
        head = ("No active facts in %s." % ", ".join(map(str, requested))
                if requested else "No facts yet.")
        msg = head + "\n" + _topic_hint(con, args)
        return ToolResult(dict(view, message=msg), msg)
    return ToolResult(view, _facts_list_text(view, include))


def _h_facts_search(con, args):
    query = args.get("query", "")
    hits = search.search_facts(con, query, int(args.get("k") or 5), args.get("topic"),
                               use_embed=bool(args.get("useEmbed", True)),
                               exclude_topics=args.get("excludeTopics"),
                               min_sim=args.get("minSim"))
    if not hits:
        msg = "No facts match the query.\n" + _topic_hint(con, args)
        return ToolResult({"query": query, "hits": [], "message": msg}, msg)
    return ToolResult({"query": query, "hits": hits},
                      "Facts:\n" + "\n".join(
                          "  #%s:%d (score %.4f, %s) %s%s%s" % (
                              h["topic"], h["num"], h["score"], h["via"], h["text"],
                              (" (%s)" % h["added"]) if h.get("added") else "",
                              ("\n    links: " + ", ".join(h["links"]))
                              if h.get("links") else "")
                          for h in hits))


def _h_recall(con, args):
    """P2.4: "where is it and why did we decide this?" in one round trip.

    Facts and code are searched separately and returned as separate sections —
    a fact never enters the code ranking and no symbol ever stands in for a
    decision. Each side keeps its own provenance (``via``, ``links``,
    freshness).
    """
    query = args.get("query", "")
    if not isinstance(query, str) or not query.strip():
        msg = "recall: 'query' is required."
        return ToolResult({"query": query, "facts": [], "code": [], "message": msg}, msg)
    k = int(args.get("k") or 5)
    use_embed = bool(args.get("useEmbed", True))
    min_sim = args.get("minSim")
    fact_hits = search.search_facts(con, query, k, args.get("topic"),
                                    use_embed=use_embed,
                                    exclude_topics=args.get("excludeTopics"),
                                    min_sim=min_sim)
    code_hits = search.search_symbols(con, query, k, use_embed=use_embed,
                                      min_sim=min_sim)
    parts = ["Facts:"]
    if fact_hits:
        parts.extend("  #%s:%d (score %.4f, %s) %s%s%s" % (
            h["topic"], h["num"], h["score"], h["via"], h["text"],
            (" (%s)" % h["added"]) if h.get("added") else "",
            ("\n    links: " + ", ".join(h["links"])) if h.get("links") else "")
            for h in fact_hits)
    else:
        parts.append("  none — facts_add writes one, or rephrase the query")
    parts.append("Code:")
    stale = []
    if code_hits:
        parts.extend("  " + _fmt_symbol_compact(s) for s in code_hits)
        stale_lines, stale = freshness.stale_report(
            [s.get("freshness") for s in code_hits])
        parts.extend(stale_lines)
    else:
        parts.append("  none — rephrase, or use text_search for exact literals")
    data = {"query": query, "facts": fact_hits, "code": code_hits, "stale": stale}
    note = _index_stale_note(con)
    if note:
        parts.append(note)
        data["indexNote"] = note
    if not fact_hits and not code_hits:
        msg = ("Nothing matches %r in memory or code — rephrase, or "
               "write the decision down with facts_add." % query)
        data["message"] = msg
        parts.append(msg)  # the text view is what the model reads, so the miss
        # guidance belongs there too — an invisible miss is still a miss
    return ToolResult(data, "\n".join(parts))


def _h_decisions_for(con, args):
    """P4.1: the compliance query — which decisions govern this file/symbol?"""
    path = args.get("path")
    symbol = str(args.get("symbol") or "").strip()
    k = max(1, min(int(args.get("k") or 10), 50))
    if not path and not symbol:
        msg = ("decisions_for: provide 'path' and/or 'symbol' — the file or "
               "symbol to check the recorded decisions against.")
        return ToolResult({"path": path, "symbol": symbol or None,
                           "hits": [], "message": msg}, msg)
    view = search.decisions_for(con, path=path, symbol=symbol or None, k=k)
    hits = view["hits"]
    data = {"path": path, "symbol": symbol or None, "total": view["total"]}
    if hits:
        parts = [path] if path else []
        if symbol:
            parts.append("symbol %r" % symbol)
        lines = ["Decisions governing %s:" % " and ".join(parts)]
        for h in hits:
            lines.append("  #%s:%d (%s) %s%s" % (
                h["topic"], h["num"], h["via"], h["text"],
                (" (%s)" % h["added"]) if h.get("added") else ""))
        if view["total"] > len(hits):
            lines.append("... %d more; raise k." % (view["total"] - len(hits)))
        data["hits"] = hits
        return ToolResult(data, "\n".join(lines))
    # a miss is a signal, not a failure (P3.1): say what governs nothing, and why
    lines = []
    if path:
        lines.append("No recorded decision governs %r." % path)
        full = config.safe_path(root(), path)
        known = (con.execute("SELECT 1 FROM file WHERE path = ?", (path,))
                 .fetchone() is not None
                 or (full is not None and os.path.isfile(full)))
        if known:
            lines.append("The file is known but nothing in memory names or links "
                         "it — a real answer: it is ungoverned. Record the "
                         "decision with facts_add, or search the mechanism with "
                         "facts_search.")
        else:
            lines.append("No such file under the project root and none in the "
                         "index — check the path, or index_rebuild(path=%r)."
                         % path)
    if symbol:
        lines.append("No recorded decision governs symbol %r." % symbol)
        if search.symbol_by_name(con, symbol):
            lines.append("The symbol is indexed; the gap is in memory — "
                         "facts_add records the missing decision.")
        else:
            lines.append(_fmt_miss(con, symbol))
    data["hits"] = []
    data["message"] = "\n".join(lines)
    return ToolResult(data, data["message"])


# review_brief caps (P4.3): the brief stays bounded for a large path list —
# stated in the tool description, so an LLM splitting a review knows the shape.
REVIEW_MAX_PATHS = 10
REVIEW_SYMBOL_CAP = 15
REVIEW_CALLER_CAP = 6
REVIEW_DECISION_CAP = 3


def _h_review_brief(con, args):
    """P4.3: the reviewer's checklist in one call — what a file defines, who
    calls it (tests vs source), which decisions govern it, whether the index
    is fresh. The composition `recall` does for search, for review."""
    raw = args.get("paths")
    if isinstance(raw, str):
        raw = [raw]
    paths = []
    for p in raw or []:
        p = _norm_path(p)
        if p and p not in paths:
            paths.append(p)
    if not paths:
        msg = ("review_brief: 'paths' is required — the files you touched "
               "(from git), as project-relative paths.")
        return ToolResult({"paths": [], "files": [], "message": msg}, msg)
    for p in paths:
        if config.safe_path(root(), p) is None:
            msg = "path escapes the project root: %r" % p
            return ToolResult({"paths": [], "files": [], "message": msg}, msg)
    omitted = max(0, len(paths) - REVIEW_MAX_PATHS)
    paths = paths[:REVIEW_MAX_PATHS]

    files_out = []
    actions = []
    parts = ["Review brief — %d file%s%s:" % (
        len(paths), "" if len(paths) == 1 else "s",
        " (%d more omitted, max %d per call)" % (omitted, REVIEW_MAX_PATHS)
        if omitted else "")]
    for rp in paths:
        rows = con.execute(
            "SELECT qual, kind, start, end, sig FROM sym WHERE file = ? "
            "ORDER BY start", (rp,)).fetchall()
        state = freshness.file_state(con, root(), rp)
        dec = search.decisions_for(con, path=rp, k=REVIEW_DECISION_CAP)
        sec = [rp + freshness.marker(state)]
        syms_out = []
        if rows:
            over = len(rows) > REVIEW_SYMBOL_CAP
            sec.append("  symbols (%d%s):" % (len(rows), "+" if over else ""))
            for qual, kind, start, end, sig in rows[:REVIEW_SYMBOL_CAP]:
                calls = search.review_callers(con, qual, REVIEW_CALLER_CAP + 1)
                more = len(calls) > REVIEW_CALLER_CAP
                calls = calls[:REVIEW_CALLER_CAP]
                n_test = sum(1 for c in calls if config.is_test_path(c["file"]))
                sec.append("    %d-%d  %s [%s]  %s" % (
                    start, end, qual, kind, (sig or "")[:120]))
                if calls:
                    sec.append("      callers: %d%s (%d source, %d test): %s" % (
                        len(calls), "+" if more else "",
                        len(calls) - n_test, n_test,
                        "; ".join("%s:%d%s" % (
                            c["file"], c["line"],
                            " [test]" if config.is_test_path(c["file"]) else "")
                            for c in calls)))
                else:
                    sec.append("      callers: none in the index")
                syms_out.append({
                    "qual": qual, "kind": kind, "start": start, "end": end,
                    "sig": sig,
                    "callers": {
                        "source": len(calls) - n_test, "tests": n_test,
                        "more": more,
                        "sites": [{"file": c["file"], "line": c["line"],
                                   "isTest": config.is_test_path(c["file"])}
                                  for c in calls]}})
            if over:
                sec.append("    ... %d more symbols; file_outline(path=%r)"
                           % (len(rows) - REVIEW_SYMBOL_CAP, rp))
        else:
            sec.append("  symbols: %s" % (
                "none — file is not indexed" if not state["indexed"]
                else "none — file defines no symbols"))
        if dec["hits"]:
            sec.append("  decisions (%d%s):" % (
                dec["total"], "+" if dec["total"] > len(dec["hits"]) else ""))
            for h in dec["hits"]:
                sec.append("    #%s:%d (%s) %s%s" % (
                    h["topic"], h["num"], h["via"], h["text"],
                    (" (%s)" % h["added"]) if h.get("added") else ""))
            if dec["total"] > len(dec["hits"]):
                sec.append("    ... %d more; decisions_for(path=%r)"
                           % (dec["total"] - len(dec["hits"]), rp))
        else:
            sec.append("  decisions: none recorded for this path")
        stale_lines, stale = freshness.stale_report([state])
        sec.extend(stale_lines)
        actions.extend(stale)
        parts.append("\n".join(sec))
        files_out.append({"path": rp, "freshness": state, "symbols": syms_out,
                          "decisions": dec["hits"],
                          "decisionsTotal": dec["total"]})
    data = {"paths": paths, "files": files_out, "stale": actions}
    if omitted:
        data["omittedPaths"] = omitted
    return ToolResult(data, "\n".join(parts))


def _h_facts_add(con, args):
    result = facts.add_fact(con, args.get("text", ""), args.get("topic"),
                            force=bool(args.get("force")))
    n, changed = facts.rebuild_facts(con)
    data = dict(result, documents=n, rebuilt=changed)
    if not result["added"]:
        msg = "Skipped: duplicates #%s:%d (%s); %d documents." % (
            result["topic"], result["duplicate_of"], result["matched"], n)
        return ToolResult(data, msg)
    msg = "Fact written to topic %s; %d documents, %d rebuilt." % (
        result["topic"], n, len(changed))
    return ToolResult(data, msg)


def _h_memory_lint(con, args):
    report = facts.lint(con, apply=bool(args.get("apply")),
                        min_sim=args.get("minSim"),
                        stale_days=args.get("staleDays"))
    rows = report["findings"]
    if not rows:
        msg = "Memory is clean: %d topics, no duplicates or stale facts." % (
            report["topics"])
        return ToolResult(dict(report, message=msg), msg)
    lines = ["Memory lint: %d finding(s), %d exact duplicate(s) removed."
             % (len(rows), report["removed"])]
    for f in rows:
        lines.append("  %s: #%s:%d%s — %s" % (
            f["kind"], f["topic"], f["num"], facts.finding_detail(f), f["text"][:160]))
    return ToolResult(report, "\n".join(lines))


def _rebuild_worker(db_path, root_dir, paths, force, advance):
    """The background half of index_rebuild: its own connection (the tool's
    belongs to the request thread and must not be shared), progress published
    per chunk by index_paths, and a failure recorded in meta instead of dying
    silently with the thread (decision 6)."""
    con = db.connect(db_path)
    try:
        codeindex.index_paths(con, root_dir, paths, force=force,
                              advance_parser_gen=advance, publish=True)
    except Exception as exc:
        try:
            codeindex.error_record(con, exc)
        except Exception:
            pass  # the run is lost either way; stats must not throw on report
    finally:
        con.close()


def _h_index_rebuild(con, args):
    """Async rebuild with a single-runner guard (P11 decision 4).

    The run happens in a daemon thread; this call returns as soon as the
    progress key is seeded. A second call while a live run exists is
    refused with its progress; a dead-pid key means an interrupted run —
    it is cleared and the new run resumes over the committed chunks (P9).
    """
    sub = args.get("path")
    try:
        paths = list(codeindex.index_targets(root(), sub))
    except ValueError as exc:
        msg = str(exc)
        return ToolResult({"path": sub, "message": msg}, msg)
    force = bool(args.get("force"))
    prog, live = codeindex.progress_read(con)
    if live:
        msg = ("already indexing: %s/%s files done — poll index_stats "
               "for progress" % (prog.get("done_files"),
                                 prog.get("total_files")))
        return ToolResult({"started": False, "indexing": prog,
                           "message": msg}, msg)
    advance = not sub
    mode = "full" if advance else "partial"
    codeindex.progress_start(con, len(paths), mode)
    codeindex.error_clear(con)
    db_path = search._db_main_path(con)
    if db_path is None:
        # A :memory: database cannot be shared with another thread's
        # connection: run inline so the tool still indexes something.
        try:
            codeindex.index_paths(con, root(), paths, force=force,
                                  advance_parser_gen=advance, publish=True)
        except Exception as exc:
            codeindex.error_record(con, exc)
            return ToolResult({"started": False, "message": str(exc)},
                              str(exc))
        return ToolResult({"started": True, "path": sub, "files": len(paths),
                           "mode": mode, "inline": True},
                          "Index: %d file(s) indexed inline (:memory: db)."
                          % len(paths))
    worker = threading.Thread(target=_rebuild_worker,
                              args=(db_path, root(), paths, force, advance),
                              daemon=True)
    worker.start()
    msg = ("index started in background: %d file(s), mode %s — poll "
           "index_stats for progress" % (len(paths), mode))
    return ToolResult({"started": True, "path": sub, "files": len(paths),
                       "mode": mode}, msg)


def _h_index_stats(con, args):
    st = search.stats(con, freshness=args.get("freshness") is not False,
                      deep=bool(args.get("deep", False)))
    warnings = search.stats_warnings(st)
    # The optional tree-sitter dependency changes parse quality, so its state
    # is part of the index report: heuristics alone still work, just coarser.
    parser = ("tree-sitter" if codeparse_ts.available() else
              "heuristics (install .[treesitter] for grammar parsing)")
    # P15: ephemeral mode keeps the model in RAM at rest — the window state
    # (idle|loaded|degraded) is what "is VRAM serving indexing right now?"
    # means; None outside ephemeral, so other modes render byte-identical.
    gpu = (" · gpu: %s" % st["embedGpu"]) if st.get("embedGpu") else ""
    # P17: the shared daemon's state, daemon mode only (None otherwise).
    daemon = ((" · daemon: %s" % st["embedDaemon"])
              if st.get("embedDaemon") else "")
    text = ("semantic-memory index\n  root: %s\n  files: %d\n  symbols: %d\n"
            "  calls: %d\n  languages: %s\n  parser: %s\n  embeddings: %s · provider: %s%s%s · %s symbols "
            "with a vector · vector search: %s%s" % (
                st["root"], st["files"], st["symbols"], st["calls"],
                ", ".join("%s:%d" % (k, v) for k, v in st["languages"].items()),
                parser,
                "on" if st["embedded"] else "off",
                st.get("embedProvider") or "-", gpu, daemon,
                st["vector_coverage"],
                st["vectorMode"],
                "".join("\n  " + w for w in warnings)))
    extra = []
    if st.get("indexing"):
        prog = st["indexing"]
        extra.append("  indexing: %s/%s files · mode %s · pid %s · %ss elapsed"
                     % (prog.get("done_files"), prog.get("total_files"),
                        prog.get("mode"), prog.get("pid"),
                        st.get("indexingElapsedS")))
    if st.get("indexError"):
        err = st["indexError"]
        extra.append("  last index run failed: %s (%s)"
                     % (err.get("message"), err.get("time")))
    if st["staleFiles"] or st["missingFiles"]:
        extra.append("  freshness: %d stale · %d missing; "
                     "call index_rebuild() to refresh"
                     % (st["staleFiles"], st["missingFiles"]))
    if st["unindexedFiles"]:
        extra.append("  unindexed: %d file(s)" % st["unindexedFiles"])
    if config.coverage_note():
        extra.append("  index coverage: " + config.coverage_note())
    if extra:
        text += "\n" + "\n".join(extra)
    return ToolResult(dict(st, warnings=warnings, parser=parser), text)


def _h_batch(con, args):
    """Run up to 8 subcalls under one shared output budget.

    Each entry carries the subcall's own `data` (JSON) or `error`; the batch text
    is assembled from the subcall texts, exactly as a single call would render.
    """
    calls = args.get("calls")
    if not isinstance(calls, list) or not calls:
        msg = "batch: 'calls' must be a non-empty array."
        return ToolResult({"calls": [], "message": msg}, msg)
    if len(calls) > 8:
        msg = "batch: at most 8 subcalls (got %d)." % len(calls)
        return ToolResult({"calls": [], "message": msg}, msg)
    cap = max(1, int(args.get("maxResultChars") or 20000))
    entries, sections, seen, duplicates, used = [], [], set(), 0, 0
    truncated = False
    for call in calls:
        if not isinstance(call, dict) or not isinstance(call.get("name"), str):
            entry = {"name": None, "arguments": {},
                     "error": "each call needs a string 'name'"}
            section = "--- invalid call\nerror: each call needs a string 'name'"
        else:
            sub_name = call["name"]
            sub_args = call.get("arguments") or {}
            if not isinstance(sub_args, dict):
                sub_args = {}
            encoded = json.dumps(sub_args, sort_keys=True, default=str)
            label = "%s %s" % (sub_name, encoded)
            if sub_name == "batch":
                entry = {"name": sub_name, "arguments": sub_args,
                         "error": "batch cannot be nested"}
                text = "error: batch cannot be nested"
            else:
                key = (sub_name, encoded)
                if key in seen:
                    duplicates += 1
                    continue
                seen.add(key)
                entry = {"name": sub_name, "arguments": sub_args}
                norm, error = _normalize_args(dict(sub_args))
                if error:
                    entry["error"] = error
                    text = error
                else:
                    try:
                        result = _dispatch(con, sub_name, norm)
                    except Exception as exc:
                        entry["error"] = "%s: %s" % (type(exc).__name__, exc)
                        text = "error: %s" % entry["error"]
                    else:
                        entry["data"] = result.data
                        text = result.text
            section = "--- %s\n%s" % (label, text)
        if used + len(section) > cap:
            truncated = True
            entries.append({"error": "output budget exhausted "
                            "(maxResultChars=%d)" % cap})
            sections.append("--- truncated\nerror: output budget exhausted "
                            "(maxResultChars=%d)" % cap)
            break
        used += len(section)
        entries.append(entry)
        sections.append(section)
    text = "batch (%d result(s)):\n%s" % (len(sections), "\n".join(sections))
    if duplicates:
        text += "\nbatch: %d duplicate call(s) omitted." % duplicates
    if len(text) > cap:
        text = text[:max(0, cap - len("… [truncated]"))] + "… [truncated]"
    return ToolResult({"calls": entries, "budget": cap, "truncated": truncated},
                      text)


HANDLERS = {
    "code_search": _h_code_search,
    "text_search": _h_text_search,
    "symbol": _h_symbol,
    "callers": _h_callers,
    "callees": _h_callees,
    "references": _h_references,
    "file_outline": _h_file_outline,
    "file_read": _h_file_read,
    "project_map": _h_project_map,
    "code_dupes": _h_code_dupes,
    "topics_list": _h_topics_list,
    "facts_list": _h_facts_list,
    "facts_search": _h_facts_search,
    "recall": _h_recall,
    "decisions_for": _h_decisions_for,
    "review_brief": _h_review_brief,
    "facts_add": _h_facts_add,
    "memory_lint": _h_memory_lint,
    "index_rebuild": _h_index_rebuild,
    "index_stats": _h_index_stats,
    "batch": _h_batch,
}


def call_tool(con, name, args):
    args, error = _normalize_args(args)
    if error:
        # keep text mode byte-compatible, but a JSON client must not have to
        # parse a bare error string as JSON
        return ToolResult({"error": error}, error).render(args.get("format"))
    return _dispatch(con, name, args).render(args.get("format"))


def _dispatch(con, name, args):
    """Tool name → handler. The registry is the dispatch table; unknown names raise."""
    handler = HANDLERS.get(name)
    if handler is None:
        raise ValueError("unknown tool %r" % name)
    return handler(con, args)


def _numbered(text, start):
    out = []
    for i, line in enumerate(text.splitlines(), start):
        out.append("    %4d | %s" % (i, line))
    return "\n".join(out)


def _stream():
    """Raw byte stream of stdout; wrappers (captured output, notebooks) have none."""
    return getattr(sys.stdout, "buffer", None)


def _send(obj):
    payload = json.dumps(obj, ensure_ascii=False).encode("utf-8") + b"\n"
    stream = _stream()
    if stream is None:
        sys.stdout.write(payload.decode("utf-8"))
        sys.stdout.flush()
        return
    stream.write(payload)
    stream.flush()


def _reply(request, result=None, error=None):
    if error:
        _send({"jsonrpc": "2.0", "id": request.get("id"),
               "error": {"code": -32603, "message": str(error)}})
    else:
        _send({"jsonrpc": "2.0", "id": request.get("id"), "result": result})


def serve():
    con = None
    stdin = getattr(sys.stdin, "buffer", sys.stdin)
    for line in stdin:
        line = line.strip()
        if not line:
            continue
        if isinstance(line, bytes):
            try:
                line = line.decode("utf-8")
            except UnicodeDecodeError:
                continue
        try:
            req = json.loads(line)
        except json.JSONDecodeError:
            continue
        method = req.get("method")
        if req.get("id") is None and method and method.startswith("notifications/"):
            continue
        try:
            if method == "initialize":
                version = req.get("params", {}).get("protocolVersion") or PROTOCOL
                _reply(req, {"protocolVersion": version if version in
                             (PROTOCOL, "2025-06-10", "2025-03-26") else PROTOCOL,
                             "capabilities": {"tools": {}}, "serverInfo": SERVER})
            elif method == "tools/list":
                _reply(req, {"tools": TOOLS})
            elif method == "ping":
                _reply(req, {})
            elif method == "tools/call":
                if con is None:
                    con = open_db()
                text = call_tool(con, req.get("params", {}).get("name"),
                                 req.get("params", {}).get("arguments"))
                _reply(req, {"content": [{"type": "text", "text": text}],
                             "isError": False})
            else:
                _send({"jsonrpc": "2.0", "id": req.get("id"),
                       "error": {"code": -32601, "message": "method not supported"}})
        except Exception as exc:
            _reply(req, error=exc)


if __name__ == "__main__":
    serve()
