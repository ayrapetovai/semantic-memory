r"""semantic-memory CLI.

  python -m semantic_memory.cli index [path] [--force]     index code under the root
  python -m semantic_memory.cli serve                      MCP server on stdio
  python -m semantic_memory.cli code "hybrid search" [-k 8] [--lang python] [--path sub]
                                       [--scope all|source|tests] [--glob G]
                                       [--exclude-glob G] [--no-dedupe] [--fast]
  python -m semantic_memory.cli symbol Class.method        symbol body
  python -m semantic_memory.cli callers name | callees name | refs name
  python -m semantic_memory.cli outline path               file outline
  python -m semantic_memory.cli map [--path sub]           project files
  python -m semantic_memory.cli dupes [--scope all|source|tests] [--min-sim 0.60] [--path sub]
                                       cross-file copy-paste candidates (same name, similar body)
  python -m semantic_memory.cli facts "cooling fan" [-k 8] [--topic node] [--min-sim 0.35]
  python -m semantic_memory.cli facts --list [-k 50] [--topic node] [--archived]
  python -m semantic_memory.cli recall "cooling fan" [-k 8] [--topic node]
                                       [--min-sim 0.35] [--exclude-topic chat] [--no-embed]
  python -m semantic_memory.cli topics                    memory topics and counts
  python -m semantic_memory.cli add "a fact" [--topic flow] [--force]
  python -m semantic_memory.cli lint [--apply]
  python -m semantic_memory.cli gc [--days 90] [--dry-run]
  python -m semantic_memory.cli stats
"""

import argparse
import os
import sys

from . import codeindex, config, db, embed, facts, freshness, gc, mcp_server, search


def root(args):
    value = args.root or os.environ.get("SEMANTIC_MEMORY_ROOT")
    return os.path.abspath(os.path.expanduser(value)) if value else os.getcwd()


def main(argv=None):
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    parser = argparse.ArgumentParser(description="semantic-memory: fact memory + code index")
    parser.add_argument("command", help="index|serve|code|recall|symbol|callers|callees|"
                                        "refs|outline|map|dupes|facts|topics|add|lint|gc|stats")
    parser.add_argument("arg", nargs="?", default="")
    parser.add_argument("--root", default=None, help="code root of the project (defaults to cwd)")
    parser.add_argument("-k", "--k", type=int, default=8, help="number of results")
    parser.add_argument("--topic", default=None, help="fact topic")
    parser.add_argument("--lang", default=None, help="filter by language")
    parser.add_argument("--path", default=None, help="filter by path substring")
    parser.add_argument("--scope", default=None, choices=["all", "source", "tests"],
                        help="code: all (default, test/bench hits deprioritized), "
                             "source (no test/bench/fixture paths) or tests (only them)")
    parser.add_argument("--glob", default=None,
                        help="code: only paths matching the glob ('*' stays inside a "
                             "directory, '**' crosses; '*.py' matches at any depth)")
    parser.add_argument("--exclude-glob", default=None,
                        help="code: exclude paths matching the same glob syntax")
    parser.add_argument("--no-dedupe", action="store_true",
                        help="code: keep every hit instead of collapsing same-name symbols")
    parser.add_argument("--no-embed", action="store_true", help="search without vectors")
    parser.add_argument("--fast", action="store_true",
                        help="fast exact-token mode: bm25 ranking only, no model inference")
    parser.add_argument("--compact", action="store_true",
                        help="code: one line per hit, without signature or doc")
    parser.add_argument("--min-sim", type=float, default=None,
                        help="minimum vector similarity for hits found by meaning only "
                             "(facts and code; exact-token hits are never filtered)")
    parser.add_argument("--exclude-topic", action="append", default=None,
                        help="omit a fact topic (repeatable)")
    parser.add_argument("--list", action="store_true",
                        help="facts: list a topic's bullets instead of searching")
    parser.add_argument("--archived", action="store_true",
                        help="facts --list: include archived and superseded bullets")
    parser.add_argument("--force", action="store_true", help="rebuild/index bypassing checks")
    parser.add_argument("--apply", action="store_true", help="lint: remove exact duplicates")
    parser.add_argument("--days", type=int, default=None, help="gc: delete index files older than N days")
    parser.add_argument("--dry-run", action="store_true", help="gc: report without deleting")
    parser.add_argument("--deep", action="store_true",
                        help="stats: walk the tree for files not in the index")
    parser.add_argument("--no-freshness", action="store_true",
                        help="stats: skip stale/missing file checks")
    args = parser.parse_args(argv)

    rt = root(args)
    cmd = args.command

    if cmd == "serve":
        mcp_server.serve()
        return 0

    con = db.connect(config.db_path(rt))

    # memory/*.md is the source of truth; a fresh or stale DB must not answer
    # "no facts" just because nobody ran the index explicitly.
    if cmd in ("facts", "recall", "lint", "stats"):
        facts.rebuild_facts(con)

    if cmd == "index":
        # P9: per-chunk progress on stderr (stdout stays the result channel).
        def _progress(done, total):
            print("index: %d/%d files" % (done, total), file=sys.stderr)

        try:
            if args.arg:
                paths = codeindex.index_targets(rt, args.arg)
                files, symbols, changed = codeindex.index_paths(
                    con, rt, paths, force=args.force, progress=_progress,
                    publish=True)
                removed = []
            else:
                files, symbols, changed, removed = codeindex.index_root(
                    con, rt, force=args.force, progress=_progress,
                    publish=True)
        except ValueError as exc:
            print(str(exc))
            return 1
        print("index: %d files, %d symbols, rebuilt %d, removed %d"
              % (files, symbols, len(changed), len(removed)))
        return 0

    if cmd == "stats":
        st = search.stats(con, freshness=not args.no_freshness, deep=args.deep)
        print("root: %s" % st["root"])
        print("facts: %d · files: %d · symbols: %d · calls: %d"
              % (st["facts"], st["files"], st["symbols"], st["calls"]))
        print("languages: %s" % ", ".join("%s:%d" % kv for kv in st["languages"].items()))
        # P15: the ephemeral VRAM window state, ephemeral mode only.
        gpu = (" · gpu: %s" % st["embedGpu"]) if st.get("embedGpu") else ""
        # P17: the shared daemon's state, daemon mode only.
        daemon = ((" · daemon: %s" % st["embedDaemon"])
                  if st.get("embedDaemon") else "")
        print("embeddings: %s · provider: %s%s%s · %s symbols with a vector · vector search: %s · model: %s"
              % ("on" if st["embedded"] else "off",
                 st.get("embedProvider") or "-", gpu, daemon,
                 st["vector_coverage"],
                 st["vectorMode"], config.MODEL_NAME))
        if st.get("indexing"):
            prog = st["indexing"]
            print("indexing: %s/%s files · mode %s · pid %s · elapsed %ss"
                  % (prog.get("done_files"), prog.get("total_files"),
                     prog.get("mode"), prog.get("pid"),
                     st.get("indexingElapsedS")))
        if st.get("indexError"):
            err = st["indexError"]
            print("index error: %s (%s)" % (err.get("message"), err.get("time")))
        print("db: %s · %d bytes · wal %d · shm %d"
              % (st["dbPath"] or "(memory)", st["dbBytes"], st["walBytes"], st["shmBytes"]))
        print("head: %s · %s" % (st["indexHead"] or "(none)",
                                 st["indexHeadTime"] or "(none)"))
        print("indexed: %s .. %s" % (st["oldestIndexedAt"] or "(empty)",
                                     st["newestIndexedAt"] or "(empty)"))
        if st["staleFiles"] is None:
            print("freshness: not checked")
        else:
            print("freshness: %d stale · %d missing"
                  % (st["staleFiles"], st["missingFiles"]))
        if st["unindexedFiles"] is None:
            print("unindexed: not checked")
        else:
            print("unindexed: %d file(s)" % st["unindexedFiles"])
            for path in st["unindexedPaths"]:
                print("  %s" % path)
        for warning in search.stats_warnings(st):
            print(warning)
        if config.coverage_note():
            print("index coverage: " + config.coverage_note())
        return 0

    if cmd == "add":
        result = facts.add_fact(con, args.arg, args.topic, force=args.force)
        n, changed = facts.rebuild_facts(con)
        if not result["added"]:
            print("skipped: duplicates #%s:%d (%s); %d documents"
                  % (result["topic"], result["duplicate_of"], result["matched"], n))
        else:
            print("fact written to %s; %d documents, rebuilt %d"
                  % (result["topic"], n, len(changed)))
        return 0

    if cmd == "topics":
        counts = facts.topic_counts()
        names = [t for t in facts.known_topics(con) if counts.get(t)]
        if not names:
            print("no topics yet: add one with `add`")
            return 0
        for t in names:
            print("%s (%d %s)" % (t, counts[t],
                                  "fact" if counts[t] == 1 else "facts"))
        return 0

    hint_args = {"topic": args.topic, "excludeTopics": args.exclude_topic}
    if cmd == "facts":
        if args.list:
            view = facts.list_facts(topics=[args.topic] if args.topic else None,
                                    limit=args.k, include_archive=args.archived)
            if not view["rows"]:
                print("No active facts.\n" + mcp_server._topic_hint(con, hint_args))
                return 0
            for r in view["rows"]:
                tag = (" [archived]" if r["archived"]
                       else " [superseded %s]" % r["superseded"] if r["superseded"] else "")
                print("%s%s  %s%s" % (
                    facts.fact_ref(r), tag, r["text"],
                    (" (%s)" % r["added"]) if r.get("added") else ""))
            if view["truncated"]:
                print("... %d more; raise -k" % view["truncated"])
            if view["hidden"] and not args.archived:
                print("%d archived/superseded bullets are history, not searchable; "
                      "use --archived" % view["hidden"])
            return 0
        hits = search.search_facts(con, args.arg, args.k, args.topic,
                                   use_embed=not args.no_embed,
                                   exclude_topics=args.exclude_topic,
                                   min_sim=args.min_sim)
        if not hits:
            print("No facts match the query.\n" + mcp_server._topic_hint(con, hint_args))
            return 0
        for h in hits:
            print("#%s:%d  %.4f  %s  %s%s" % (
                h["topic"], h["num"], h["score"], h["via"], h["text"],
                (" (%s)" % h["added"]) if h.get("added") else ""))
            if h.get("links"):
                print("    links: %s" % ", ".join(h["links"]))
        return 0

    if cmd == "recall":
        # P2.4: "where is it and why did we decide this?" in one call — the two
        # result streams stay separate, exactly as in the recall MCP tool.
        if not args.arg.strip():
            print("recall: a query is required")
            return 1
        fact_hits = search.search_facts(con, args.arg, args.k, args.topic,
                                        use_embed=not args.no_embed,
                                        exclude_topics=args.exclude_topic,
                                        min_sim=args.min_sim)
        code_hits = search.search_symbols(con, args.arg, args.k,
                                          use_embed=not args.no_embed,
                                          min_sim=args.min_sim)
        print("Facts:")
        if fact_hits:
            for h in fact_hits:
                print("#%s:%d  %.4f  %s  %s%s" % (
                    h["topic"], h["num"], h["score"], h["via"], h["text"],
                    (" (%s)" % h["added"]) if h.get("added") else ""))
                if h.get("links"):
                    print("    links: %s" % ", ".join(h["links"]))
        else:
            print("  none — add writes one, or rephrase the query")
        print("Code:")
        if code_hits:
            for s in code_hits:
                print("  " + mcp_server._fmt_symbol_compact(s))
        else:
            print("  none — rephrase, or use text_search for exact literals")
        return 0

    if cmd == "code":
        hits = search.search_symbols(con, args.arg, args.k, args.lang, args.path,
                                     use_embed=not args.no_embed, fast=args.fast,
                                     min_sim=args.min_sim,
                                     scope=args.scope or "all", glob=args.glob,
                                     exclude_glob=args.exclude_glob,
                                     dedupe=not args.no_dedupe)
        if not hits:
            # the floor only bites when a vector branch ran; --no-embed, --fast or a
            # missing model means nothing was filtered, so blaming the floor is a lie
            why = ("no symbols matched the exact tokens"
                   if args.no_embed or args.fast or not embed.available()
                   else "no symbols above the relevance floor")
            print("%s: rephrase it, narrow the tree with `--path`, "
                  "or look the name up with `symbol`" % why)
            print("hint: %s; use `rg --hidden` for the rest"
                  % config.dot_dirs_note())
            return 0
        for s in hits:
            if args.compact:
                print(mcp_server._fmt_symbol_compact(s))
                continue
            sim = " sim=%.2f" % s["sim"] if s.get("sim") is not None else ""
            print("%s:%d-%d  %s [%s]  %.4f via=%s%s%s" %
                  (s["file"], s["start"], s["end"], s["qual"], s["kind"],
                   s["score"], s["via"], sim, freshness.marker(s.get("freshness"))))
            if s["sig"]:
                print("    %s" % s["sig"][:120])
        return 0

    if cmd == "symbol":
        found = search.symbol_by_name(con, args.arg)
        if not found:
            print("Symbol %r is not in the index." % args.arg)
            for c in search.symbol_candidates(con, args.arg):
                print("  near: %s  (%s:%d, score %.2f)" % (
                    c["qual"], c["file"], c["start"], c["score"]))
            likely = codeindex.live_name_candidates(con, rt, args.arg)
            for path in likely:
                print("  likely unindexed or stale: %s" % path)
            if likely:
                print("  reindex with: index %s" % likely[0])
            return 1
        for s in found[:3]:
            print("%s:%d-%d  %s [%s]%s" % (
                s["file"], s["start"], s["end"], s["qual"], s["kind"],
                freshness.marker(s.get("freshness"))))
            body = search.symbol_body(con, s["id"])
            if body:
                note = freshness.snapshot_note(body.get("freshness"))
                if note:
                    print("    body (%s):" % note)
                for i, line in enumerate(body["body"].splitlines(), s["start"]):
                    print("    %4d | %s" % (i, line))
        return 0

    if cmd in ("callers", "callees", "refs"):
        if cmd == "callers":
            rows = search.callers(con, args.arg)
            print("called from:")
            for r in rows:
                print("  %s:%d  %s [%s]%s" % (
                    r["file"], r["line"], r["qual"] or "(module)",
                    r["kind"] or "module", freshness.marker(r.get("freshness"))))
        elif cmd == "callees":
            print("calls:")
            for r in search.callees(con, args.arg):
                print("  %s:%d  %s%s" % (
                    r["file"], r["line"], r["callee"],
                    " [%s]" % r["kind"] if r.get("kind") else ""))
        else:
            print("used in:")
            for r in search.references(con, args.arg):
                print("  %s:%d%s" % (r["file"], r["line"],
                                     freshness.marker(r.get("freshness"))))
        return 0

    if cmd == "outline":
        rows = con.execute("SELECT qual, kind, start, end, sig FROM sym WHERE file = ? "
                           "ORDER BY start", (args.arg,)).fetchall()
        state = freshness.file_state(con, rt, args.arg)
        if not rows:
            # A symbol-less file can still be indexed (a facade, a
            # constants-only module): report what the index knows instead of
            # claiming a miss the file row does not support.
            row = con.execute("SELECT lines, bytes, summary FROM file "
                              "WHERE path = ?", (args.arg,)).fetchone()
            if row:
                print("file indexed, no symbols: %d lines, %d bytes" % row[:2])
                print("  %s%s" % (row[2], freshness.marker(state)))
                return 0
            print("file not indexed: %s"
                  % codeindex.not_indexed_reason(rt, args.arg))
            return 1
        print("outline of %s%s:" % (args.arg, freshness.marker(state)))
        for r in rows:
            print("  %d-%d  %s [%s]  %s" % (r[2], r[3], r[0], r[1], (r[4] or "")[:100]))
        return 0

    if cmd == "lint":
        report = facts.lint(con, apply=args.apply, min_sim=args.min_sim,
                            stale_days=args.days)
        rows = report["findings"]
        if not rows:
            print("memory clean: %d topics, no duplicates or stale facts"
                  % report["topics"])
            return 0
        for f in rows:
            detail = facts.finding_detail(f)
            print("%s #%s:%d%s  %s" % (f["kind"], f["topic"], f["num"], detail,
                                       f["text"][:160]))
        print("%d finding(s), %d exact duplicate(s) removed"
              % (len(rows), report["removed"]))
        return 0

    if cmd == "gc":
        if config.DB:
            print("gc: SEMANTIC_MEMORY_DB is set (one shared file); nothing to collect")
            return 0
        directory = config.index_dir(rt)
        found = gc.collect(directory, days=args.days, keep_roots=[rt])
        if not found:
            print("gc: no orphaned index files in %s" % directory)
            return 0
        total = sum(size for _, _, _, size in found) / (1024.0 * 1024.0)
        for path, rp, reason, size in found:
            print("%s  %.1f MB  %s  %s" % (path, size / (1024.0 * 1024.0), reason, rp or "-"))
        if args.dry_run:
            print("gc: dry run, %d file(s), %.1f MB" % (len(found), total))
            return 0
        for path, _, _, _ in found:
            gc.remove(path)
        print("gc: removed %d file(s), %.1f MB" % (len(found), total))
        return 0

    if cmd == "map":
        for f in search.file_map(con, args.path, args.k):
            print("  %s (%s, %d lines) — %s%s" % (
                f["path"], f["lang"], f["lines"], f["summary"],
                freshness.marker(f.get("freshness"))))
        return 0

    if cmd == "dupes":
        res = search.find_dupes(con, scope=args.scope or "source",
                                min_sim=args.min_sim, path_filter=args.path,
                                limit=args.k)
        pairs = res["pairs"]
        if not pairs:
            print("dupes: no same-name symbol pair reaches %.2f body similarity (scope: %s)"
                  % (res["threshold"], res["scope"]))
            if res["skipped"]:
                print("  %d pair(s) set aside by scope; --scope all shows them"
                      % res["skipped"])
            return 0
        print("dupes: %d pair(s) at >= %.2f body similarity (scope: %s)"
              % (res["total"], res["threshold"], res["scope"]))
        for pair in pairs:
            print("  %.3f  %s" % (pair["sim"], pair["name"]))
            for side in (pair["a"], pair["b"]):
                print("      %s:%d  %s [%s]"
                      % (side["file"], side["start"], side["qual"], side["kind"]))
        if res["skipped"]:
            print("  %d pair(s) set aside by scope; --scope all shows them"
                  % res["skipped"])
        if res["total"] > len(pairs):
            print("  ... %d more; raise -k" % (res["total"] - len(pairs)))
        for name, count in res["capped"]:
            print("  note: %r has %d symbols, compared the first %d"
                  % (name, count, config.DUPES_MAX_PER_NAME))
        return 0

    print("unknown command: %s" % cmd)
    return 1


if __name__ == "__main__":
    sys.exit(main())
