r"""semantic-memory CLI.

  python -m semantic_memory.cli index [path] [--force]     index code under the root
  python -m semantic_memory.cli migrate-index              move the index to the XDG cache
  python -m semantic_memory.cli serve                      MCP server on stdio
  python -m semantic_memory.cli code "hybrid search" [-k 8] [--lang python] [--path sub]
  python -m semantic_memory.cli symbol Class.method        symbol body
  python -m semantic_memory.cli callers name | callees name | refs name
  python -m semantic_memory.cli outline path               file outline
  python -m semantic_memory.cli map [--path sub]           project files
  python -m semantic_memory.cli facts "cooling fan" [--topic node] [--min-sim 0.35]
  python -m semantic_memory.cli add "a fact" [--topic flow] [--force]
  python -m semantic_memory.cli lint [--apply]
  python -m semantic_memory.cli gc [--days 90] [--dry-run]
  python -m semantic_memory.cli stats
"""

import argparse
import os
import sys

from . import codeindex, config, db, embed, facts, freshness, gc, mcp_server, migrate, search


def root(args):
    value = args.root or os.environ.get("SEMANTIC_MEMORY_ROOT")
    return os.path.abspath(os.path.expanduser(value)) if value else os.getcwd()


def main(argv=None):
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    parser = argparse.ArgumentParser(description="semantic-memory: fact memory + code index")
    parser.add_argument("command", help="index|migrate-index|serve|code|symbol|callers|callees|"
                                        "refs|outline|map|facts|add|lint|gc|stats")
    parser.add_argument("arg", nargs="?", default="")
    parser.add_argument("--root", default=None, help="code root of the project (defaults to cwd)")
    parser.add_argument("-k", "--k", type=int, default=8, help="number of results")
    parser.add_argument("--topic", default=None, help="fact topic")
    parser.add_argument("--lang", default=None, help="filter by language")
    parser.add_argument("--path", default=None, help="filter by path substring")
    parser.add_argument("--no-embed", action="store_true", help="search without vectors")
    parser.add_argument("--min-sim", type=float, default=None,
                        help="minimum vector similarity for hits found by meaning only "
                             "(facts and code; exact-token hits are never filtered)")
    parser.add_argument("--exclude-topic", action="append", default=None,
                        help="omit a fact topic (repeatable)")
    parser.add_argument("--force", action="store_true", help="rebuild/index bypassing checks")
    parser.add_argument("--apply", action="store_true", help="lint: remove exact duplicates")
    parser.add_argument("--days", type=int, default=None, help="gc: delete index files older than N days")
    parser.add_argument("--dry-run", action="store_true", help="gc: report without deleting")
    direction = parser.add_mutually_exclusive_group()
    direction.add_argument("--to-xdg", action="store_true",
                           help="migrate-index: move a legacy .indexes DB to the XDG cache")
    direction.add_argument("--to-legacy", action="store_true",
                           help="migrate-index: move the XDG cache DB back to .indexes")
    args = parser.parse_args(argv)

    rt = root(args)
    cmd = args.command

    if cmd == "migrate-index":
        try:
            source, dest, moved = migrate.migrate_index(
                rt, to_legacy=args.to_legacy, force=args.force)
        except migrate.MigrationError as exc:
            print(str(exc))
            return 1
        if moved:
            print("migrate-index: %s -> %s" % (source, dest))
        else:
            print("migrate-index: already at %s" % dest)
        return 0

    if cmd == "serve":
        config.warn_legacy(rt)
        mcp_server.serve()
        return 0

    config.warn_legacy(rt)
    con = db.connect(config.db_path(rt))

    # memory/*.md is the source of truth; a fresh or stale DB must not answer
    # "no facts" just because nobody ran the index explicitly.
    if cmd in ("facts", "lint", "stats"):
        facts.rebuild_facts(con)

    if cmd == "index":
        try:
            if args.arg:
                paths = codeindex.index_targets(rt, args.arg)
                files, symbols, changed = codeindex.index_paths(
                    con, rt, paths, force=args.force)
                removed = []
            else:
                files, symbols, changed, removed = codeindex.index_root(
                    con, rt, force=args.force)
        except ValueError as exc:
            print(str(exc))
            return 1
        print("index: %d files, %d symbols, rebuilt %d, removed %d"
              % (files, symbols, len(changed), len(removed)))
        return 0

    if cmd == "stats":
        st = search.stats(con)
        print("root: %s" % st["root"])
        print("facts: %d · files: %d · symbols: %d · calls: %d"
              % (st["facts"], st["files"], st["symbols"], st["calls"]))
        print("languages: %s" % ", ".join("%s:%d" % kv for kv in st["languages"].items()))
        print("embeddings: %s · %s symbols with a vector · model: %s" %
              ("on" if st["embedded"] else "off", st["vector_coverage"], config.MODEL_NAME))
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

    if cmd == "facts":
        hits = search.search_facts(con, args.arg, args.k, args.topic,
                                   use_embed=not args.no_embed,
                                   exclude_topics=args.exclude_topic,
                                   min_sim=args.min_sim)
        if not hits:
            print("no facts")
            return 0
        for h in hits:
            print("#%s:%d  %.4f  %s  %s%s" % (
                h["topic"], h["num"], h["score"], h["via"], h["text"],
                (" (%s)" % h["added"]) if h.get("added") else ""))
        return 0

    if cmd == "code":
        hits = search.search_symbols(con, args.arg, args.k, args.lang, args.path,
                                     use_embed=not args.no_embed, min_sim=args.min_sim)
        if not hits:
            # the floor only bites when a vector branch ran; --no-embed or a missing
            # model means nothing was filtered, so blaming the floor here is a lie
            why = ("no symbols matched the exact tokens"
                   if args.no_embed or not embed.available()
                   else "no symbols above the relevance floor")
            print("%s: rephrase it, narrow the tree with `--path`, "
                  "or look the name up with `symbol`" % why)
            print("hint: among dot-directories only .opencode and .github are indexed; "
                  "use `rg --hidden` for the rest")
            return 0
        for s in hits:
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
            print("calls: " + ", ".join(search.callees(con, args.arg)))
        else:
            print("used in:")
            for r in search.references(con, args.arg):
                print("  %s:%d%s" % (r["file"], r["line"],
                                     freshness.marker(r.get("freshness"))))
        return 0

    if cmd == "outline":
        rows = con.execute("SELECT qual, kind, start, end, sig FROM sym WHERE file = ? "
                           "ORDER BY start", (args.arg,)).fetchall()
        if not rows:
            print("file not indexed")
            return 1
        state = freshness.file_state(con, rt, args.arg)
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
            detail = ""
            if f["kind"] in ("duplicate", "near-duplicate"):
                detail = " of #%s:%d" % (f["topic"], f["of"])
            elif f["kind"] == "stale":
                detail = " age %d days" % f["age"]
            print("%s #%s:%d%s  %s" % (f["kind"], f["topic"], f["num"], detail,
                                       f["text"][:160]))
        print("%d finding(s), %d exact duplicate(s) removed"
              % (len(rows), report["removed"]))
        return 0

    if cmd == "gc":
        if config.DB:
            print("gc: SEMANTIC_MEMORY_DB is set (one shared file); nothing to collect")
            return 0
        dirs = [config.index_dir(rt), config.legacy_index_dir(rt)]
        dirs = list(dict.fromkeys(os.path.abspath(d) for d in dirs))
        found = []
        for directory in dirs:
            found.extend(gc.collect(directory, days=args.days, keep_roots=[rt]))
        found.sort(key=lambda item: item[0])
        if not found:
            print("gc: no orphaned index files in %s" % ", ".join(dirs))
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

    print("unknown command: %s" % cmd)
    return 1


if __name__ == "__main__":
    sys.exit(main())
