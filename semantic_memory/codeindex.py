r"""Code index: file walk, symbols, calls, references, file summary.

Symbol ids are stable: meta "file:<path>" pins the file number, and a symbol gets
file_index * MAX_SYMBOLS_PER_FILE + position. A file is rebuilt only when its
sha256 changed; a deleted file is dropped from the index.
"""

import datetime
import hashlib
import os
import subprocess

from . import codeparse, codeparse_ts, config, db, embed

MAX_SYMBOLS_PER_FILE = 10000
# The stamp flips when the optional tree-sitter dependency appears or goes,
# so a fresh install re-parses every file with the better parser.
PARSER_GEN = "3-ts" if codeparse_ts.AVAILABLE else "3"
PARSER_GEN_KEY = "parser_gen"


def rel(path, root):
    return os.path.relpath(path, root).replace("\\", "/")


def _eligible_file(path):
    """Whether a path is a code file within the indexing limits."""
    ext = os.path.splitext(path)[1].lower()
    if ext in config.SKIP_SUFFIXES or ext not in config.CODE_EXT:
        return False
    try:
        return os.path.getsize(path) <= config.MAX_FILE_BYTES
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


def index_paths(con, root, paths, force=False, advance_parser_gen=False):
    """Index the given files, skipping unchanged ones. Returns (files, symbols, changed).

    A parser-generation mismatch forces a reparse even when a file's hash is
    unchanged. Only a full-root caller should advance the stored generation;
    a partial reindex leaves the old stamp in place so other files are still
    reparsed on their next visit.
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
        con.commit()
        return 0, 0, []

    texts = [embed_text(s) for _, fp, _, _, _ in parsed
             for s in fp.symbols[:MAX_SYMBOLS_PER_FILE]]
    vectors = embed.embed(texts)
    if vectors is not None and len(vectors) != len(texts):
        # vectors are attached by position, so a short batch would give later symbols
        # the wrong vector: drop the whole batch and let index_root re-embed later
        vectors = None
    files = 0
    symbols = 0
    indexed_at = _now_iso()
    for rp, fp, digest, size, mtime_ns in parsed:
        purge_file(con, rp)
        base = file_base(con, rp)
        # vectors follow the order of parsed files, so a symbol takes start + i;
        # the running counter already counts the symbols of this file.
        start = symbols
        for i, sym in enumerate(fp.symbols[:MAX_SYMBOLS_PER_FILE]):
            rid = base + i + 1
            con.execute(
                "INSERT INTO sym (id, file, name, qual, kind, start, end, sig, doc, body)"
                " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (rid, rp, sym.name, sym.qual, sym.kind, sym.start, sym.end,
                 sym.sig, sym.doc, sym.body),
            )
            con.execute("INSERT INTO sym_fts (rowid, text, file, lang) VALUES (?, ?, ?, ?)",
                        (rid, fts_text(sym), rp, fp.lang))
            if vectors is not None:
                con.execute("INSERT INTO sym_vec (id, emb) VALUES (?, ?)",
                            (rid, embed.pack(vectors[start + i])))
            symbols += 1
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
        files += 1
    if mark_gen:
        _mark_parser_gen(con)
    db.bump_vecgen(con)
    con.commit()
    return files, symbols, [rp for rp, _, _, _, _ in parsed]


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


def index_root(con, root, force=False):
    """Full walk of the root; embeddings are recomputed only for files that changed."""
    paths = iter_code(root)
    files, symbols, changed = index_paths(
        con, root, paths, force=force, advance_parser_gen=True)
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
