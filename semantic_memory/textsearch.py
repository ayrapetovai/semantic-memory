r"""Live literal/regex text search over project files.

The grep side of the tool surface: `text_search` walks the tree at call time
instead of querying the SQLite index, so config keys, comments, regexes and
files the code index does not cover (.md, .yaml, .toml, and dot-directories
on request) are searchable. Results are capped (matches, output characters,
file size), binary files are skipped, and .gitignore rules are honored.
"""

import os
import re

from . import config


class TextSearchError(ValueError):
    """Bad tool arguments: invalid regex, path escape, literal+regex together."""


def _clip(text):
    """Clip one output line so a minified file cannot dominate the answer."""
    if len(text) > config.TEXT_SEARCH_LINE_CHARS:
        return text[:config.TEXT_SEARCH_LINE_CHARS] + "…"
    return text


def _compile_matcher(pattern, regex, case_sensitive):
    """Pattern → line predicate. Literal is the default; regex must be asked for."""
    if regex:
        flags = 0 if case_sensitive else re.IGNORECASE
        try:
            rx = re.compile(pattern, flags)
        except re.error as exc:
            raise TextSearchError("invalid regex %r: %s" % (pattern, exc))
        return lambda text: rx.search(text) is not None
    if case_sensitive:
        return lambda text: pattern in text
    low = pattern.lower()
    return lambda text: low in text.lower()


def _glob_to_regex(glob):
    """User glob → regex on the root-relative path.

    `**` crosses directory separators, `*` and `?` do not. A glob without a
    separator ("*.yml") matches at any depth, like a basename pattern.
    """
    glob = str(glob).replace("\\", "/")
    while glob.startswith("./"):
        glob = glob[2:]
    glob = glob.lstrip("/")
    out = []
    i = 0
    while i < len(glob):
        if glob.startswith("**/", i):
            out.append("(?:[^/]+/)*")
            i += 3
        elif glob.startswith("**", i):
            out.append(".*")
            i += 2
        elif glob[i] == "*":
            out.append("[^/]*")
            i += 1
        elif glob[i] == "?":
            out.append("[^/]")
            i += 1
        else:
            out.append(re.escape(glob[i]))
            i += 1
    pat = "".join(out)
    if "/" not in glob:
        pat = "(?:[^/]*/)*" + pat
    return re.compile(pat + "$")


def _translate_gitignore(pat):
    """One gitignore pattern body → regex source; `/`-free parts match any depth."""
    out = []
    i = 0
    n = len(pat)
    while i < n:
        c = pat[i]
        if c == "*":
            j = i
            while j < n and pat[j] == "*":
                j += 1
            if j - i >= 2:
                if j < n and pat[j] == "/":
                    out.append("(?:[^/]+/)*")  # "**/" — zero or more directories
                    i = j + 1
                else:
                    out.append(".*")
                    i = j
            else:
                out.append("[^/]*")
                i = j
        elif c == "?":
            out.append("[^/]")
            i += 1
        elif c == "[":
            j = i + 1
            if j < n and pat[j] == "!":
                j += 1
            if j < n and pat[j] == "]":
                j += 1
            while j < n and pat[j] != "]":
                j += 1
            if j >= n:
                out.append(r"\[")
                i += 1
            else:
                cls = pat[i + 1:j]
                if cls.startswith("!"):
                    cls = "^" + cls[1:]
                out.append("[" + cls + "]")
                i = j + 1
        else:
            out.append(re.escape(c))
            i += 1
    return "".join(out)


def _gitignore_rule(line):
    """One .gitignore line → (regex, negated, dir_only), or None for blank/comment."""
    pat = line.rstrip()
    if not pat or pat.startswith("#"):
        return None
    negated = pat.startswith("!")
    if negated:
        pat = pat[1:]
    if not pat:
        return None
    dir_only = pat.endswith("/")
    if dir_only:
        pat = pat[:-1]
    if not pat:
        return None
    # A separator in the middle or at the start anchors the pattern to the
    # .gitignore's own directory; otherwise it may match at any depth.
    anchored = "/" in pat
    pat = pat.lstrip("/")
    trans = _translate_gitignore(pat)
    src = ("^" + trans + "$") if anchored else ("^(?:[^/]*/)*" + trans + "$")
    try:
        return re.compile(src), negated, dir_only
    except re.error:
        return None


def _load_gitignore(path):
    rules = []
    try:
        with open(path, "r", encoding="utf-8", errors="replace") as f:
            for line in f:
                rule = _gitignore_rule(line)
                if rule:
                    rules.append(rule)
    except OSError:
        return None
    return rules or None


def _under(target, base):
    """Whether target is inside base (absolute paths), as a "/"-relative path."""
    sub = os.path.relpath(target, base).replace(os.sep, "/")
    return not (sub == os.pardir or sub.startswith(os.pardir + "/"))


def _is_ignored(target, is_dir, stack):
    """Last matching .gitignore rule wins; dir-only rules only match directories."""
    state = False
    for base, rules in stack:
        if not _under(target, base):
            continue
        sub = os.path.relpath(target, base).replace(os.sep, "/")
        for rx, negated, dir_only in rules:
            if dir_only and not is_dir:
                continue
            if rx.match(sub):
                state = not negated
    return state


def _gitignore_chain(root, walk_root):
    """.gitignore rules from the project root down to (excluding) walk_root."""
    stack = []
    if os.path.abspath(walk_root) == os.path.abspath(root):
        return stack
    cur = root
    for part in os.path.relpath(walk_root, root).split(os.sep)[:-1]:
        cur = os.path.join(cur, part)
        gi = os.path.join(cur, ".gitignore")
        if os.path.isfile(gi):
            rules = _load_gitignore(gi)
            if rules:
                stack.append((cur, rules))
    return stack


def _iter_files(root, include_hidden, max_file_bytes, only=None):
    """Yield (abs_path, root-relative path) for searchable files under root.

    Skips config.SKIP_DIRS and SKIP_SUFFIXES, hidden paths unless requested,
    .gitignore'd paths, binary files and files over max_file_bytes. `only`
    names one explicit file or directory to search instead of walking root;
    an explicit path bypasses the ignore and hidden rules, never the size cap.
    """
    root = os.path.abspath(root)
    walk_root = root
    if only is not None:
        if os.path.isfile(only):
            try:
                if os.path.getsize(only) <= max_file_bytes:
                    yield only, os.path.relpath(only, root).replace(os.sep, "/")
            except OSError:
                pass
            return
        walk_root = only
    stack = _gitignore_chain(root, walk_root)  # (base dir, rules), root first
    for dirpath, dirnames, filenames in os.walk(walk_root):
        while stack and not _under(dirpath, stack[-1][0]):
            stack.pop()
        gi = os.path.join(dirpath, ".gitignore")
        if os.path.isfile(gi):
            rules = _load_gitignore(gi)
            if rules:
                stack.append((dirpath, rules))
        dirnames.sort()
        keep = []
        for d in dirnames:
            if d in config.SKIP_DIRS:
                continue
            if d.startswith(".") and not include_hidden:
                continue
            if _is_ignored(os.path.join(dirpath, d), True, stack):
                continue
            keep.append(d)
        dirnames[:] = keep
        filenames.sort()
        for name in filenames:
            if os.path.splitext(name)[1].lower() in config.SKIP_SUFFIXES:
                continue
            if name.startswith(".") and not include_hidden:
                continue
            full = os.path.join(dirpath, name)
            if _is_ignored(full, False, stack):
                continue
            try:
                if os.path.getsize(full) > max_file_bytes:
                    continue
            except OSError:
                continue
            yield full, os.path.relpath(full, root).replace(os.sep, "/")


def _read_lines(full):
    """File lines for matching, or None when binary or unreadable."""
    try:
        with open(full, "rb") as f:
            head = f.read(config.TEXT_SEARCH_BINARY_SNIFF)
            if b"\x00" in head:
                return None
            data = head + f.read()
    except OSError:
        return None
    return data.decode("utf-8", errors="replace").splitlines()


def search(root, pattern, literal=True, regex=False, path=None, glob=None,
           context_lines=0, max_matches=None, max_bytes=None,
           include_hidden=False, case_sensitive=False):
    r"""Literal or regex search over live files under `root`.

    Returns {"pattern", "mode", "matches", "count", "files", "truncated",
    "stopReason"}; each match carries file/line/text plus `before`/`after`
    context lines. Walking stops early at max_matches or the output character
    cap, and `truncated` says so — the answer is bounded, not exhaustive.
    """
    if literal and regex:
        raise TextSearchError("pass either literal or regex, not both")
    if not isinstance(pattern, str) or not pattern:
        raise TextSearchError("'pattern' is required")
    try:
        context_lines = max(0, min(int(context_lines or 0), 20))
        max_matches = int(max_matches) if max_matches else config.TEXT_SEARCH_MAX_MATCHES
        max_bytes = int(max_bytes) if max_bytes else config.TEXT_SEARCH_MAX_FILE_BYTES
    except (TypeError, ValueError):
        raise TextSearchError("contextLines, maxMatches and maxBytes must be integers")
    if max_matches < 1:
        raise TextSearchError("maxMatches must be at least 1")
    if max_bytes < 1:
        raise TextSearchError("maxBytes must be at least 1")

    root = os.path.abspath(root)
    only = None
    if path:
        only = config.safe_path(root, path)
        if only is None:
            raise TextSearchError("path escapes the project root: %r" % path)
    matcher = _compile_matcher(pattern, bool(regex), bool(case_sensitive))
    glob_re = _glob_to_regex(glob) if glob else None

    matches = []
    files = set()
    chars = 0
    truncated = False
    stop_reason = None
    for full, rel in _iter_files(root, bool(include_hidden), max_bytes, only=only):
        if len(matches) >= max_matches:
            truncated, stop_reason = True, "maxMatches"
            break
        if glob_re and not glob_re.match(rel):
            continue
        lines = _read_lines(full)
        if lines is None:
            continue
        stop = False
        for i, text in enumerate(lines):
            if not matcher(text):
                continue
            if len(matches) >= max_matches:
                truncated, stop_reason = True, "maxMatches"
                stop = True
                break
            before = [{"n": j, "text": _clip(lines[j - 1])}
                      for j in range(max(1, i + 1 - context_lines), i + 1)]
            after = [{"n": j, "text": _clip(lines[j - 1])}
                     for j in range(i + 2,
                                    min(len(lines), i + 1 + context_lines) + 1)]
            size = len(_clip(text)) + sum(len(c["text"]) for c in before + after)
            size += 12 * (len(before) + len(after) + 1)  # "file:NNN: " prefixes
            if chars + size > config.TEXT_SEARCH_MAX_CHARS:
                truncated, stop_reason = True, "maxChars"
                stop = True
                break
            matches.append({"file": rel, "line": i + 1, "text": _clip(text),
                            "before": before, "after": after})
            chars += size
            files.add(rel)
        if stop:
            break
    return {"pattern": pattern, "mode": "regex" if regex else "literal",
            "matches": matches, "count": len(matches), "files": len(files),
            "truncated": truncated, "stopReason": stop_reason}