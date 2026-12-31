r"""Code index: file walk, symbols, calls, references, file summary.

Symbol ids are stable: meta "file:<path>" pins the file number, and a symbol gets
file_index * MAX_SYMBOLS_PER_FILE + position. A file is rebuilt only when its
sha256 changed; a deleted file is dropped from the index.
"""

import contextlib
import datetime
import hashlib
import json
import os
import subprocess

from . import codeparse, codeparse_ts, config, db, embed

MAX_SYMBOLS_PER_FILE = 10000
# The stamp flips when the optional tree-sitter dependency appears or goes,
# so a fresh install re-parses every file with the better parser. Generation
# 4 adds the preamble (module) symbol: files indexed by an older generation
# lack it, so the next full run reparses every file.
PARSER_GEN = "4-ts" if codeparse_ts.AVAILABLE else "4"
PARSER_GEN_KEY = "parser_gen"


def rel(path, root):
    return os.path.relpath(path, root).replace("\\", "/")


def _eligible_file(path):
    """Whether a path is a code file within the indexing limits.

    The size cap is per extension (P8 decision 4): markdown registries are
    legitimately large prose (config.size_limit), code stays at MAX_FILE_BYTES.
    """
    ext = os.path.splitext(path)[1].lower()
    if ext in config.SKIP_SUFFIXES or ext not in config.CODE_EXT:
        return False
    try:
        return os.path.getsize(path) <= config.size_limit(ext)
    except OSError:
        return False


def _coverage_ok(rel_path):
    """Whether a walk-relative path passes the configured coverage globs.

    config.INDEX_EXCLUDE_RES removes matches; config.INDEX_INCLUDE_RES keeps
    only matches when set (exclude wins). Both are empty by default, so the
    default walk is unchanged.
    """
    if any(rx.match(rel_path) for rx in config.INDEX_EXCLUDE_RES):
        return False
    if config.INDEX_INCLUDE_RES and not any(
            rx.match(rel_path) for rx in config.INDEX_INCLUDE_RES):
        return False
    return True


def not_indexed_reason(root, rel_path):
    """Why a path has no file row, one short phrase for the outline tools.

    Checks the walk's own gates in order (path safety, directory gates,
    extension, coverage globs, size); a path that passes all of them simply
    has not been indexed yet.
    """
    full = config.safe_path(root, rel_path)
    if full is None:
        return "path escapes the root"
    if not os.path.isfile(full):
        return "file not found"
    for part in rel_path.replace("\\", "/").split("/")[:-1]:
        if part in config.SKIP_DIRS:
            return "directory %r is skipped" % part
        if part.startswith(".") and part not in config.ALLOW_DOT_DIRS:
            return "dot-directory %r is not indexed" % part
    ext = os.path.splitext(full)[1].lower()
    if ext in config.SKIP_SUFFIXES:
        return "extension %r is never indexed" % ext
    if ext not in config.CODE_EXT:
        return "extension %r is not indexed" % (ext or "(none)")
    if not _coverage_ok(rel_path.replace("\\", "/")):
        return "excluded by the coverage globs"
    try:
        if os.path.getsize(full) > config.size_limit(ext):
            return "file is over the size limit"
    except OSError:
        return "file is unreadable"
    return "new since the last index — run index"


def _walk_code(root):
    """Yield eligible code files under root in a stable order.

    Applies the directory gates (SKIP_DIRS, ALLOW_DOT_DIRS) and the configured
    include/exclude coverage globs (config.INDEX_*_RES).
    """
    root = os.path.abspath(root)
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = sorted(
            d for d in dirnames
            if d not in config.SKIP_DIRS
            and (not d.startswith(".") or d in config.ALLOW_DOT_DIRS))
        for name in sorted(filenames):
            full = os.path.join(dirpath, name)
            if _eligible_file(full) and _coverage_ok(rel(full, root)):
                yield full


def iter_code(root):
    """Files worth indexing (languages from config.CODE_EXT, coverage globs)."""
    return sorted(_walk_code(root))


def index_targets(root, sub=None):
    """Files for a full or partial rebuild.

    `sub` may name a directory or a single source file. A missing path yields an
    empty list so an explicit rebuild reports "no changes" instead of crashing.
    Coverage globs apply to both: a file they exclude is not rebuildable even
    when named explicitly.
    """
    if not sub:
        return iter_code(root)
    full = config.safe_path(root, sub)
    if full is None:
        raise ValueError("path escapes the project root: %r" % sub)
    if os.path.isdir(full):
        return iter_code(full)
    if (os.path.isfile(full) and _eligible_file(full)
            and _coverage_ok(rel(full, root))):
        return [full]
    return []


def _now_iso():
    return datetime.datetime.now(datetime.timezone.utc).isoformat(
        timespec="seconds").replace("+00:00", "Z")


# P11 observability: an in-flight run publishes its progress to meta after
# every chunk commit, so any process (MCP server, CLI, ad-hoc script) can
# read it through WAL while the run is going; the key is deleted when the
# run completes. A key whose pid is dead means the run died mid-way: the
# committed chunks are durable (P9) and the next run resumes by hash.
PROGRESS_KEY = "index_progress"
ERROR_KEY = "index_error"


def pid_alive(pid):
    """Whether a pid recorded in a progress key still belongs to a live process.

    Pid reuse can in principle resurrect a dead key as "live"; the window is
    tiny and the cost of a duplicate run is one wasted pass, so liveness is
    checked, not guaranteed.
    """
    try:
        pid = int(pid)
    except (TypeError, ValueError):
        return False
    if pid <= 0:
        return False
    if os.name == "nt":
        import ctypes
        kernel32 = ctypes.windll.kernel32
        # PROCESS_QUERY_LIMITED_INFORMATION (0x1000) suffices for the exit
        # code query; STILL_ACTIVE is 259. The handle types must be declared:
        # ctypes' default c_int restype would truncate a 64-bit HANDLE.
        kernel32.OpenProcess.restype = ctypes.c_void_p
        kernel32.OpenProcess.argtypes = (ctypes.c_ulong, ctypes.c_bool,
                                         ctypes.c_ulong)
        kernel32.GetExitCodeProcess.argtypes = (
            ctypes.c_void_p, ctypes.POINTER(ctypes.c_ulong))
        kernel32.CloseHandle.argtypes = (ctypes.c_void_p,)
        handle = kernel32.OpenProcess(0x1000, False, pid)
        if not handle:
            return False
        try:
            code = ctypes.c_ulong()
            if not kernel32.GetExitCodeProcess(handle, ctypes.byref(code)):
                return False
            return code.value == 259
        finally:
            kernel32.CloseHandle(handle)
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True  # the process exists, it just is not ours
    except OSError:
        return False
    return True


def progress_start(con, total, mode):
    """Publish the initial progress key of a run about to start.

    The write doubles as the single-runner guard seed: it lands before the
    background thread exists, so a second request cannot slip between
    "decided to run" and "first chunk committed".
    """
    prog = {"done_files": 0, "total_files": total, "started_at": _now_iso(),
            "mode": mode, "pid": os.getpid()}
    db.meta_set(con, PROGRESS_KEY, json.dumps(prog))
    con.commit()
    return prog


def progress_read(con):
    """(progress dict, live flag) for the current key.

    (None, False) when no key; a key with a dead pid keeps its data but
    reports live=False — the run died, the key is stale, not live.
    """
    raw = db.meta_get(con, PROGRESS_KEY)
    if not raw:
        return None, False
    try:
        prog = json.loads(raw)
    except ValueError:
        return None, False
    if not isinstance(prog, dict):
        return None, False
    return prog, pid_alive(prog.get("pid"))


def progress_clear(con):
    """Delete the progress key (run completed, or a dead key being replaced)."""
    con.execute("DELETE FROM meta WHERE k = ?", (PROGRESS_KEY,))
    con.commit()


def progress_elapsed_s(prog):
    """Seconds since the run's started_at, or None when the stamp is unusable."""
    if not prog or not prog.get("started_at"):
        return None
    try:
        started = datetime.datetime.fromisoformat(
            str(prog["started_at"]).replace("Z", "+00:00"))
    except ValueError:
        return None
    if started.tzinfo is None:
        started = started.replace(tzinfo=datetime.timezone.utc)
    delta = (datetime.datetime.now(datetime.timezone.utc) - started).total_seconds()
    return round(delta, 1) if delta > 0 else 0.0


def error_record(con, exc):
    """Record a failed run: the progress key goes, the error stays for stats."""
    con.execute("DELETE FROM meta WHERE k = ?", (PROGRESS_KEY,))
    db.meta_set(con, ERROR_KEY,
                json.dumps({"message": str(exc), "time": _now_iso()}))
    con.commit()


def error_read(con):
    """The last recorded run error as a dict, or None."""
    raw = db.meta_get(con, ERROR_KEY)
    if not raw:
        return None
    try:
        err = json.loads(raw)
    except ValueError:
        return None
    return err if isinstance(err, dict) else None


def error_clear(con):
    """Drop a recorded error (a new run starts clean)."""
    con.execute("DELETE FROM meta WHERE k = ?", (ERROR_KEY,))
    con.commit()


def _parser_stale(con):
    """Whether files were parsed by an older call-extraction generation."""
    stored = db.meta_get(con, PARSER_GEN_KEY)
    if stored is None:
        # A database created before the generation stamp is stale only once it
        # actually has files; an empty database is simply new.
        return con.execute("SELECT 1 FROM file LIMIT 1").fetchone() is not None
    return stored != PARSER_GEN


def _mark_parser_gen(con):
    db.meta_set(con, PARSER_GEN_KEY, PARSER_GEN)


def _git_head(root):
    """HEAD of the indexed tree, or None outside a git repository."""
    try:
        return subprocess.check_output(
            ["git", "-C", root, "rev-parse", "HEAD"],
            text=True, stderr=subprocess.DEVNULL, timeout=2).strip() or None
    except (OSError, subprocess.SubprocessError):
        return None


def file_base(con, rel_path):
    stored = db.meta_get(con, "file:" + rel_path)
    if stored is not None:
        return int(stored) * MAX_SYMBOLS_PER_FILE
    used = [int(v) for _, v in con.execute(
        "SELECT k, v FROM meta WHERE k LIKE 'file:%'").fetchall()]
    db.meta_set(con, "file:" + rel_path, str(max(used, default=0) + 1))
    return (max(used, default=0) + 1) * MAX_SYMBOLS_PER_FILE


def purge_file(con, rel_path):
    con.execute("DELETE FROM sym_vec WHERE id IN "
                "(SELECT id FROM sym WHERE file = ?)", (rel_path,))
    con.execute("DELETE FROM sym_fts WHERE rowid IN "
                "(SELECT id FROM sym WHERE file = ?)", (rel_path,))
    con.execute("DELETE FROM call WHERE file = ?", (rel_path,))
    con.execute("DELETE FROM ref WHERE file = ?", (rel_path,))
    con.execute("DELETE FROM sym WHERE file = ?", (rel_path,))
    con.execute("DELETE FROM file WHERE path = ?", (rel_path,))


def reset_code(con):
    """Removes all code from the index (facts stay). Used when the root changes."""
    con.execute("DELETE FROM sym_vec")
    con.execute("DELETE FROM sym_fts")
    con.execute("DELETE FROM call")
    con.execute("DELETE FROM ref")
    con.execute("DELETE FROM sym")
    con.execute("DELETE FROM file")
    con.execute("DELETE FROM meta WHERE k LIKE 'file:%' OR k LIKE 'hash:%'"
                " OR k IN ('index_head', 'index_head_time', ?)",
                (PARSER_GEN_KEY,))
    db.bump_vecgen(con)
    con.commit()


def summarize(fp):
    """File summary: first docstring/comment line + counts + imports."""
    head = ""
    for line in fp.lines[:40]:
        s = line.strip()
        if s.startswith("#") and not s.startswith("#!"):
            head = s.lstrip("#").strip()
            break
        if s.startswith("//") or s.startswith("/*"):
            head = s.lstrip("/").lstrip("*").strip()
            break
        if s and not s.startswith(("import", "from", "package", "use", "@")):
            head = s[:120]
            break
    kinds = {}
    for sym in fp.symbols:
        kinds[sym.kind] = kinds.get(sym.kind, 0) + 1
    parts = ["%s: %s" % (fp.lang, ", ".join(
        "%d %s" % (n, k) for k, n in sorted(kinds.items())) or "no symbols")]
    names = [s.name for s in fp.symbols][:12]
    if names:
        parts.append("symbols: " + ", ".join(names))
    if fp.imports:
        parts.append("imports: " + ", ".join(fp.imports[:12]))
    if head:
        parts.insert(0, head)
    return " · ".join(parts)[:400]


def embed_text(sym):
    text = "%s (%s) %s %s %s" % (sym.qual, sym.kind, sym.sig, sym.doc,
                                 sym.body[:260])
    return " ".join(text.split())[:config.MAX_EMBED_CHARS]


def fts_text(sym):
    tokens = " ".join(codeparse.split_identifiers(sym.qual))
    return "%s %s\n%s\n%s %s" % (sym.qual, sym.sig, sym.body, sym.doc, tokens)


def _preamble_symbol(rp, fp):
    """Synthesized (module) symbol: the file preamble, lines 1..N.

    The preamble runs from line 1 to the line before the first parsed symbol
    — the whole file when the file has none: docstring, header comments,
    imports, __all__. This is the text that identifies a file but belongs to
    no symbol, so a per-symbol index never sees it: facades and
    constants-only modules would be invisible to code search, and every
    file's docstring would stay unsearchable. Markdown is skipped — its
    sections already cover the content. None when the preamble is blank: an
    empty file stays symbol-less and the outline tools say so honestly.
    """
    if fp.lang == "markdown":
        return None
    end = min((s.start for s in fp.symbols), default=len(fp.lines) + 1) - 1
    if end <= 0:
        return None
    lines = fp.lines[:end]
    if not any(s.strip() for s in lines):
        return None
    sig = next(s.strip() for s in lines if s.strip())
    return codeparse.Symbol(rp, rp, "module", 1, end, sig, "",
                            "\n".join(lines)[:config.MAX_BODY_CHARS])


def _indexed_symbols(rp, fp):
    """The symbols written for one file: its preamble module symbol first.

    The preamble takes slot 0, so real symbols are capped one lower; ids are
    rebuilt per file on every reindex (purge + rewrite), so the shift never
    crosses a file boundary.
    """
    pre = _preamble_symbol(rp, fp)
    cap = MAX_SYMBOLS_PER_FILE - (1 if pre is not None else 0)
    return ([pre] if pre is not None else []) + fp.symbols[:cap]


def _write_parsed_file(con, entry, span_start, all_vec, indexed_at):
    """Write one parsed file's rows (symbols, fts, vectors, calls, refs, file).

    Vectors come from all_vec at the file's span offset; a None slot means
    the chunk that covered this symbol came back short or unavailable — the
    row is written without a vector and index_root's re-embed pass recovers
    it later.
    """
    rp, fp, digest, size, mtime_ns = entry
    purge_file(con, rp)
    base = file_base(con, rp)
    for i, sym in enumerate(_indexed_symbols(rp, fp)):
        rid = base + i + 1
        con.execute(
            "INSERT INTO sym (id, file, name, qual, kind, start, end, sig, doc, body)"
            " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (rid, rp, sym.name, sym.qual, sym.kind, sym.start, sym.end,
             sym.sig, sym.doc, sym.body),
        )
        con.execute("INSERT INTO sym_fts (rowid, text, file, lang) VALUES (?, ?, ?, ?)",
                    (rid, fts_text(sym), rp, fp.lang))
        vec = all_vec[span_start + i]
        if vec is not None:
            con.execute("INSERT INTO sym_vec (id, emb) VALUES (?, ?)",
                        (rid, embed.pack(vec)))
        for call in fp.calls:
            if call.qual == sym.qual:
                con.execute(
                    "INSERT INTO call (sym_id, callee, callee_qual, kind, file, line)"
                    " VALUES (?, ?, ?, ?, ?, ?)",
                    (rid, call.callee, call.callee_qual, call.kind, rp,
                     call.line))
    # Calls at module level have no owner symbol; keep them with sym_id NULL
    # so `callers` can report them as `(module)`.
    for call in fp.calls:
        if call.qual is None:
            con.execute(
                "INSERT INTO call (sym_id, callee, callee_qual, kind, file, line)"
                " VALUES (?, ?, ?, ?, ?, ?)",
                (None, call.callee, call.callee_qual, call.kind, rp,
                 call.line))
    seen = set()
    # All identifier references: a ref in an unchanged file must still be
    # found after the definition appears in another file.
    for name, line in fp.refs:
        if (name, line) not in seen:
            seen.add((name, line))
            con.execute("INSERT INTO ref (name, file, line) VALUES (?, ?, ?)",
                        (name, rp, line))
    con.execute(
        "INSERT INTO file (path, lang, lines, bytes, hash, summary, imports,"
        " mtime_ns, indexed_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (rp, fp.lang, len(fp.lines), size, digest, summarize(fp),
         ", ".join(fp.imports[:20]), mtime_ns, indexed_at),
    )


def _embed_window(n_texts):
    """The VRAM window for the chunk loop (P15), or a no-op below the
    threshold: a run of fewer texts finishes faster on the CPU master than
    the ephemeral CUDA session costs to build. Outside ephemeral mode the
    window changes nothing — embed() routes to the at-rest model either way.
    """
    if n_texts >= config.VRAM_WINDOW_MIN_TEXTS:
        return embed.vram_window()
    return contextlib.nullcontext()


def index_paths(con, root, paths, force=False, advance_parser_gen=False,
                progress=None, publish=False):
    """Index the given files, skipping unchanged ones. Returns (files, symbols, changed).

    A parser-generation mismatch forces a reparse even when a file's hash is
    unchanged. Only a full-root caller should advance the stored generation;
    a partial reindex leaves the old stamp in place so other files are still
    reparsed on their next visit.

    P9 streaming writes: the embed+write phase runs in chunks of
    config.EMBED_CHUNK texts. After each chunk the files whose symbols all
    fall inside the embedded prefix are written and committed, so progress
    reaches the database during the run and an interrupted run loses at most
    one chunk — the next run resumes by hash. `progress(done, total)` is an
    optional callable (done = files written so far), used by the CLI for a
    stderr progress line; the MCP path stays silent.

    P11 `publish=True` additionally writes the run's progress to
    meta.index_progress after every chunk commit and deletes the key on
    completion, so other processes can watch the run (decision 1). An
    interrupted run leaves the key behind — the pid check tells readers the
    run is dead, and the resume semantics above apply.
    """
    root = os.path.abspath(root)
    db.meta_set(con, "root", root)
    stored_gen = db.meta_get(con, PARSER_GEN_KEY)
    stale = _parser_stale(con)
    force = force or stale
    mark_gen = advance_parser_gen or (stored_gen is None and not stale)
    parsed = []
    for full in paths:
        rp = rel(full, root)
        try:
            with open(full, "r", encoding="utf-8-sig", errors="replace") as f:
                text = f.read()
                st = os.fstat(f.fileno())
        except OSError:
            continue
        digest = hashlib.sha256(text.encode("utf-8")).hexdigest()
        row = con.execute("SELECT hash, mtime_ns FROM file WHERE path = ?",
                          (rp,)).fetchone()
        if not force and row and row[0] == digest:
            # The content is unchanged, but remember the new mtime so a `touch`
            # does not keep the file marked stale until the next content edit.
            if row[1] != st.st_mtime_ns:
                con.execute("UPDATE file SET mtime_ns = ? WHERE path = ?",
                            (st.st_mtime_ns, rp))
            continue
        fp = codeparse.parse(full, text)
        parsed.append((rp, fp, digest, len(text.encode("utf-8")),
                       st.st_mtime_ns))
    if not parsed:
        if mark_gen:
            _mark_parser_gen(con)
        if publish:
            progress_clear(con)
        con.commit()
        return 0, 0, []

    texts = []
    spans = []
    for rp, fp, _, _, _ in parsed:
        syms = _indexed_symbols(rp, fp)
        spans.append((len(texts), len(syms)))
        texts.extend(embed_text(s) for s in syms)

    all_vec = [None] * len(texts)
    indexed_at = _now_iso()
    total = len(parsed)
    file_ptr = 0
    reported = -1
    symbols = sum(count for _, count in spans)
    mode = "full" if advance_parser_gen else "partial"

    def publish_progress(done):
        """Refresh meta.index_progress; keeps the run's original start time."""
        if not publish:
            return
        started = None
        raw = db.meta_get(con, PROGRESS_KEY)
        if raw:
            try:
                started = json.loads(raw).get("started_at")
            except ValueError:
                started = None
        db.meta_set(con, PROGRESS_KEY, json.dumps(
            {"done_files": done, "total_files": total,
             "started_at": started or _now_iso(),
             "mode": mode, "pid": os.getpid()}))

    def write_ready(limit):
        """Write every parsed file whose symbols all fit in the embedded prefix."""
        nonlocal file_ptr
        while (file_ptr < total
               and spans[file_ptr][0] + spans[file_ptr][1] <= limit):
            _write_parsed_file(con, parsed[file_ptr], spans[file_ptr][0],
                               all_vec, indexed_at)
            file_ptr += 1

    try:
        publish_progress(0)
        con.commit()
        # P15: the window covers the whole chunk loop — the CUDA session is
        # built on the first embed inside it and dropped when the loop ends
        # (or fails), so VRAM serves indexing only, never the resting process.
        with _embed_window(len(texts)):
            for c0 in range(0, len(texts), config.EMBED_CHUNK):
                c1 = min(c0 + config.EMBED_CHUNK, len(texts))
                chunk = texts[c0:c1]
                vecs = embed.embed(chunk)
                if vecs is not None and len(vecs) == len(chunk):
                    # vectors are attached by position, so a short batch would
                    # give later symbols the wrong vector: drop only this
                    # chunk's vectors — index_root's re-embed pass recovers them.
                    for j, vec in enumerate(vecs):
                        all_vec[c0 + j] = vec
                write_ready(c1)
                publish_progress(file_ptr)
                con.commit()
                if progress is not None and file_ptr != reported:
                    reported = file_ptr
                    progress(file_ptr, total)
        # Files without symbols never enter a chunk; flush them here.
        write_ready(len(texts))
        con.commit()
        if publish:
            progress_clear(con)
        if progress is not None and file_ptr != reported:
            progress(file_ptr, total)
    except (Exception, KeyboardInterrupt):
        # Interrupted run: committed chunks are durable. Stamp the parser
        # generation only when every stored row came from this generation
        # (not stale), so the next run resumes by hash instead of reparsing;
        # over old-generation rows the stamp must wait for a full run.
        if not stale and mark_gen:
            _mark_parser_gen(con)
            con.commit()
        raise
    if mark_gen:
        _mark_parser_gen(con)
    db.bump_vecgen(con)
    con.commit()
    return file_ptr, symbols, [rp for rp, _, _, _, _ in parsed]


def live_name_candidates(con, root, name, limit=5):
    """Files that may contain an unindexed symbol, bounded on a miss only.

    Fresh indexed files are skipped: their symbols are already in the index. Files
    that are new, missing freshness metadata, or stale since indexing are checked
    by path or by the first `MISS_SCAN_BYTES` of their contents.
    """
    name = (name or "").strip()
    if not name:
        return []
    needles = {name.lower()}
    leaf = name.split(".")[-1]
    if leaf and leaf != name:
        needles.add(leaf.lower())
    indexed = {rp: mtime for rp, mtime in con.execute(
        "SELECT path, mtime_ns FROM file").fetchall()}
    found = []
    scanned = 0
    for full in _walk_code(root):
        if scanned >= config.MISS_SCAN_FILES:
            break
        scanned += 1
        rp = rel(full, root)
        try:
            mtime_ns = os.stat(full).st_mtime_ns
        except OSError:
            continue
        stored = indexed.get(rp)
        if stored is not None and stored == mtime_ns:
            continue
        low_path = rp.lower()
        if any(needle in low_path for needle in needles):
            found.append(rp)
        else:
            try:
                with open(full, "r", encoding="utf-8-sig", errors="replace") as f:
                    text = f.read(config.MISS_SCAN_BYTES)
            except OSError:
                continue
            low_text = text.lower()
            if any(needle in low_text for needle in needles):
                found.append(rp)
        if len(found) >= limit:
            break
    return found


def symbols_without_vectors(con):
    """Files whose symbols have no vector because embeddings were unavailable."""
    return [rp for (rp,) in con.execute(
        "SELECT DISTINCT s.file FROM sym s LEFT JOIN sym_vec v ON v.id = s.id"
        " WHERE v.id IS NULL").fetchall()]


def index_root(con, root, force=False, progress=None, publish=False):
    """Full walk of the root; embeddings are recomputed only for files that changed.

    `progress(done, total)` is forwarded to the main indexing pass (the
    vector-recovery pass stays silent — it is a repair tail, not a run).
    `publish` likewise covers only the main pass: the repair tail must not
    resurrect a progress key the main run just cleared.
    """
    paths = iter_code(root)
    files, symbols, changed = index_paths(
        con, root, paths, force=force, advance_parser_gen=True,
        progress=progress, publish=publish)
    stored = {p for (p,) in con.execute("SELECT path FROM file").fetchall()}
    removed = sorted(stored - {rel(p, root) for p in paths})
    for rp in removed:
        purge_file(con, rp)
        db.meta_set(con, "hash:" + rp, "")
    # symbols without a vector stay missing until embeddings run: a file indexed
    # while embed.embed returned None (model download failed, first run without
    # fastembed) is invisible to vector search, so this rebuild runs every time
    if embed.available():
        stale = symbols_without_vectors(con)
        if stale:
            index_paths(con, root, [os.path.join(root, rp) for rp in stale], force=True)
    db.meta_set(con, "embedded", "1" if embed.available() else "0")
    head = _git_head(root)
    if head:
        db.meta_set(con, "index_head", head)
        db.meta_set(con, "index_head_time", _now_iso())
    else:
        con.execute("DELETE FROM meta WHERE k IN ('index_head', 'index_head_time')")
    con.commit()
    return files, symbols, changed, removed
