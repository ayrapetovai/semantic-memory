r"""Parsing code into symbols, calls and references.

Python goes through ast: functions, classes, methods, nested defs, calls inside a
symbol, names used in the file. Other languages use regexes on the definition line
and brace counting to the end of the body; it is an approximation, but it gives the
LLM a file map and the "who calls what" step.
"""

import ast
import os
import re
from typing import NamedTuple

from . import codeparse_ts, config

KEYWORDS = {
    "if", "elif", "else", "for", "while", "switch", "case", "return", "do",
    "try", "catch", "throw", "new", "typeof", "function", "class", "def",
    "await", "yield", "assert", "delete", "in", "of", "and", "or", "not",
    "print", "lambda", "match", "with", "void", "struct", "enum",
    "public", "private", "protected", "static", "abstract", "async", "const",
    "let", "var", "use", "impl", "fn", "func", "type", "interface", "package",
    "import", "export", "from", "raise", "pass", "continue", "break",
}

IDENT_RE = re.compile(r"[A-Za-z_$][A-Za-z0-9_$]*")
CALL_RE = re.compile(
    r"(?<![\w$])([A-Za-z_$][\w$]*(?:\s*(?:\.|::)\s*[A-Za-z_$][\w$]*)*)"
    r"\s*(!)?\s*\(")
ENUM_VARIANT_RE = re.compile(
    r"^\s*(?:#\[[^\]]*\]\s*)*(?:[A-Za-z_]\w*)\s*(?:\(|\{|,|=|$)")
RUST_ARM_ARROW = "=>"
RUST_GUARD_RE = re.compile(r"\bif\b")
# Receiver names that stand for the enclosing type: `self.m` / `cls.m` / `this.m`.
RECEIVERS = frozenset(("self", "cls", "this"))
# In JS and TS a bare call inside a class binds to a module function, not to a
# method, so it must not be qualified with the class name.
NO_IMPLICIT_RECEIVER = frozenset(("javascript", "typescript"))

DEF_PATTERNS = {
    "javascript": [
        (re.compile(r"^\s*(?:export\s+)?(?:default\s+)?(?:async\s+)?function\s*\*?\s*([A-Za-z_$][\w$]*)"), "function"),
        (re.compile(r"^\s*(?:export\s+)?(?:const|let|var)\s+([A-Za-z_$][\w$]*)\s*=\s*(?:async\s*)?\([^)]*\)\s*(?:=>|\{)"), "function"),
        (re.compile(r"^\s*(?:export\s+)?(?:abstract\s+)?class\s+([A-Za-z_$][\w$]*)"), "class"),
        (re.compile(r"^\s*(?:async\s+)?([A-Za-z_$][\w$]*)\s*\([^)]*\)\s*\{"), "method"),
    ],
    "typescript": [
        (re.compile(r"^\s*(?:export\s+)?(?:default\s+)?(?:async\s+)?function\s*\*?\s*([A-Za-z_$][\w$]*)"), "function"),
        (re.compile(r"^\s*(?:export\s+)?(?:const|let|var)\s+([A-Za-z_$][\w$]*)\s*=\s*(?:async\s*)?\([^)]*\)\s*(?::[^=]*)?\s*(?:=>|\{)"), "function"),
        (re.compile(r"^\s*(?:export\s+)?(?:abstract\s+)?class\s+([A-Za-z_$][\w$]*)"), "class"),
        (re.compile(r"^\s*(?:async\s+)?([A-Za-z_$][\w$]*)\s*\([^)]*\)\s*(?::[^=]*)?\s*\{"), "method"),
        (re.compile(r"^\s*(?:export\s+)?(?:interface|type)\s+([A-Za-z_$][\w$]*)"), "type"),
    ],
    "go": [
        (re.compile(r"^func\s+(?:\([^)]*\)\s*)?([A-Za-z_]\w*)\s*\("), "function"),
        (re.compile(r"^func\s+([A-Za-z_]\w*)\s*\("), "function"),
        (re.compile(r"^type\s+([A-Za-z_]\w*)\s"), "type"),
    ],
    "rust": [
        (re.compile(r"^\s*(?:pub\s+)?(?:async\s+)?fn\s+([A-Za-z_]\w*)"), "function"),
        (re.compile(r"^\s*(?:pub\s+)?(?:struct|enum|trait|impl)\s+([A-Za-z_]\w*)"), "type"),
    ],
    "java": [
        (re.compile(r"^\s*(?:@\w+\s+)?(?:public|private|protected)?\s*(?:static\s+)?(?:abstract\s+)?(?:class|interface|enum|record)\s+([A-Za-z_]\w*)"), "class"),
        (re.compile(r"^\s*(?:@\w+\s+)?(?:public|private|protected)\s+(?:static\s+)?(?:final\s+)?[\w<>[\],\s]+?\s+([A-Za-z_]\w*)\s*\("), "method"),
    ],
    "csharp": [
        (re.compile(r"^\s*(?:public|private|protected|internal|sealed|static|abstract|partial|\s)*\b(class|interface|struct|enum|record)\s+([A-Za-z_]\w*)"), "class"),
        (re.compile(r"^\s*(?:public|private|protected|internal|static|virtual|override|async|\s)*[\w<>[\],\s]+?\s+([A-Za-z_]\w*)\s*\("), "method"),
    ],
    "cpp": [
        (re.compile(r"^\s*(?:struct|class|enum)\s+([A-Za-z_]\w*)"), "class"),
        (re.compile(r"^\s*[\w:<>~&\* ]+?\s+([A-Za-z_]\w*)\s*\([^)]*\)\s*(?:const)?\s*(?:noexcept)?\s*\{"), "function"),
    ],
    "c": [
        (re.compile(r"^\s*(?:struct|enum|union)\s+([A-Za-z_]\w*)"), "type"),
        (re.compile(r"^\s*[\w\* ]+?\s+([A-Za-z_]\w*)\s*\([^)]*\)\s*\{"), "function"),
    ],
    "ruby": [
        (re.compile(r"^\s*def\s+([A-Za-z_]\w*[?!]?)"), "function"),
        (re.compile(r"^\s*class\s+([A-Za-z_]\w*)"), "class"),
        (re.compile(r"^\s*module\s+([A-Za-z_]\w*)"), "type"),
    ],
    "php": [
        (re.compile(r"^\s*(?:final\s+|abstract\s+)?(?:class|interface|trait)\s+([A-Za-z_]\w*)"), "class"),
        (re.compile(r"^\s*(?:public|private|protected|static|\s)*function\s+([A-Za-z_]\w*)\s*\("), "function"),
    ],
}

IMPORT_RE = re.compile(
    r"^\s*(?:import|from|#include|use|require|require_once|using)\s+([\w./@:]+)"
)


class Symbol:
    __slots__ = ("name", "qual", "kind", "start", "end", "sig", "doc", "body")

    def __init__(self, name, qual, kind, start, end, sig, doc, body):
        self.name = name
        self.qual = qual
        self.kind = kind
        self.start = start
        self.end = end
        self.sig = sig
        self.doc = doc
        self.body = body


class Call(NamedTuple):
    qual: str | None
    callee: str
    callee_qual: str | None
    line: int
    kind: str | None


class FileParse:
    __slots__ = ("path", "lang", "lines", "symbols", "calls", "refs", "imports")

    def __init__(self, path, lang, lines):
        self.path = path
        self.lang = lang
        self.lines = lines
        self.symbols = []
        self.calls = []      # Call(owner qual or None, bare callee, qualified alias, line, kind)
        self.refs = []       # (name, line)
        self.imports = []


def language(path):
    return config.CODE_EXT.get(os.path.splitext(path)[1].lower())



def split_identifiers(name):
    """camelCase / snake_case → tokens for the text search."""
    parts = re.split(r"[_.\-]+", name)
    out = []
    for p in parts:
        if not p:
            continue
        out.append(p)
        camel = re.findall(r"[A-Z]+[a-z0-9]+|[A-Z]+|[a-z0-9]+", p)
        if len(camel) > 1:
            out.extend(camel)
    return [t for t in dict.fromkeys(out) if t not in KEYWORDS and len(t) > 1]


def parse(path, text):
    if text.startswith("\ufeff"):
        text = text[1:]
    lang = language(path) or "text"
    lines = text.splitlines()
    fp = FileParse(path, lang, lines)
    if lang == "markdown":
        # P8: markdown has no imports and no call graph — a prose line
        # beginning with "use " or "from " is not an import statement.
        _parse_markdown(fp)
        return fp
    for line in lines:
        m = IMPORT_RE.match(line)
        if m:
            fp.imports.append(m.group(1))
    if lang == "python":
        _parse_python(fp, text)
    elif not codeparse_ts.parse(fp, text):
        # tree-sitter unavailable or the language has no binding: heuristics.
        _parse_generic(fp)
    fp.calls = list(dict.fromkeys(fp.calls))
    return fp


def _parse_python(fp, text):
    try:
        tree = ast.parse(text)
    except SyntaxError:
        _parse_generic(fp)
        return

    def make(node, qual, kind):
        start = node.lineno
        end = getattr(node, "end_lineno", node.lineno)
        doc = ast.get_docstring(node) or ""
        sig = fp.lines[start - 1].strip()
        body = "\n".join(fp.lines[start - 1:end])[:config.MAX_BODY_CHARS]
        fp.symbols.append(Symbol(node.name, qual, kind, start, end, sig,
                                 doc[:200], body))

    def pruned(node):
        stack = [node]
        while stack:
            n = stack.pop()
            yield n
            if n is not node and isinstance(
                n, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                continue
            stack.extend(ast.iter_child_nodes(n))

    def collect(node, qual, class_qual):
        for n in pruned(node):
            _record_use(fp, n, qual, class_qual)

    def walk(node, prefix, class_qual):
        for child in ast.iter_child_nodes(node):
            if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef)):
                qual = prefix + child.name
                make(child, qual, "function")
                collect(child, qual, class_qual)
                walk(child, qual + ".", class_qual)
            elif isinstance(child, ast.ClassDef):
                qual = prefix + child.name
                make(child, qual, "class")
                # Class-body code has no implicit method receiver; methods do.
                collect(child, qual, None)
                walk(child, qual + ".", qual)
            else:
                # Outside any function/class: record module-level calls and name
                # uses. Inside a function both are already recorded by collect().
                if prefix == "":
                    _record_use(fp, child, None, None)
                walk(child, prefix, class_qual)

    walk(tree, "", None)


def _attribute_chain(node):
    """Dotted receiver for `SyncWalk.handle_symlink`, or None if not static."""
    parts = []
    while isinstance(node, ast.Attribute):
        parts.append(node.attr)
        node = node.value
    if not isinstance(node, ast.Name):
        return None
    parts.append(node.id)
    return ".".join(reversed(parts))


def _call_target(func, class_qual):
    """Return (bare callee, qualified alias) for a Python call target.

    `self.m` / `cls.m` inside a method become `Class.m`, and an explicit chain such
    as `SyncWalk.handle_symlink` is stored as written. A bare name never binds to a
    method in Python, so it gets no qualified alias: only the bare name, which is
    still resolved to a definition by name when the LLM asks for it.
    """
    if isinstance(func, ast.Name):
        bare = func.id
        return (bare, None) if bare not in KEYWORDS else (None, None)
    if isinstance(func, ast.Attribute):
        chain = _attribute_chain(func)
        bare = chain.split(".")[-1] if chain else func.attr
        if bare in KEYWORDS:
            return None, None
        if not chain:
            return bare, None  # dynamic receiver, e.g. `get().run()`: no owner
        parts = chain.split(".")
        if parts[0] in ("self", "cls") and class_qual:
            return bare, "%s.%s" % (class_qual, ".".join(parts[1:]))
        return bare, chain
    return None, None


def _record_use(fp, node, qual, class_qual=None):
    """Record a call or name use; qual is None for module-level calls."""
    if isinstance(node, ast.Call):
        callee, callee_qual = _call_target(node.func, class_qual)
        if callee:
            fp.calls.append(Call(qual, callee, callee_qual, node.lineno, None))
    elif isinstance(node, ast.Name):
        fp.refs.append((node.id, node.lineno))
    elif isinstance(node, ast.Attribute):
        fp.refs.append((node.attr, node.lineno))


def _strip_comments_strings(lines, lang):
    """Blank comments and string literals while keeping line lengths.

    Call detection runs on these lines, so text such as `given(place)` inside a
    comment or string cannot become a call row.
    """
    out = []
    in_block = False
    quote = None
    for line in lines:
        chars = list(line)
        i = 0
        while i < len(line):
            ch = line[i]
            if in_block:
                if ch == "*" and i + 1 < len(line) and line[i + 1] == "/":
                    chars[i] = chars[i + 1] = " "
                    in_block = False
                    i += 2
                    continue
                chars[i] = " "
                i += 1
                continue
            if quote:
                chars[i] = " "
                if ch == "\\" and i + 1 < len(line):
                    chars[i + 1] = " "
                    i += 2
                    continue
                if ch == quote:
                    quote = None
                i += 1
                continue
            if ch == "/" and i + 1 < len(line) and line[i + 1] == "*":
                chars[i] = chars[i + 1] = " "
                in_block = True
                i += 2
                continue
            if ch == "/" and i + 1 < len(line) and line[i + 1] == "/":
                for j in range(i, len(line)):
                    chars[j] = " "
                break
            if ch == "#" and lang in ("python", "ruby", "php"):
                for j in range(i, len(line)):
                    chars[j] = " "
                break
            if ch in ('"', "'", "`") and not (
                    ch == "'" and lang == "rust" and not _rust_char_literal(line, i)):
                quote = ch
                chars[i] = " "
            i += 1
        out.append("".join(chars))
    return out


def _rust_char_literal(line, i):
    """Distinguish `'x'` from a lifetime such as `'static`."""
    end = line.find("'", i + 1)
    return end != -1 and end - i <= 4


def _owner_map(symbols):
    """Assign each line to its innermost symbol, so nested calls appear once."""
    owners = {}
    for sym in symbols:
        for line in range(sym.start, sym.end + 1):
            current = owners.get(line)
            if current is None or (sym.start, -sym.end) > (current.start, -current.end):
                owners[line] = sym
    return owners


def _class_qual(sym, symbols):
    """Nearest enclosing class/type qual for implicit receiver resolution."""
    if sym is None:
        return None
    if sym.kind in ("class", "type"):
        return sym.qual
    outer = [c for c in symbols
             if c.kind in ("class", "type") and c.start <= sym.start <= c.end]
    if not outer:
        return None
    return min(outer, key=lambda c: c.end - c.start).qual


def _enum_variant_lines(fp, masked):
    """Line numbers that declare enum variants such as `Copy(Place),`."""
    lines = set()
    for sym in fp.symbols:
        if not re.match(r"^\s*(?:pub\s+)?enum\b", masked[sym.start - 1]):
            continue
        for j in range(sym.start, min(sym.end, len(masked))):
            if masked[j].strip() and ENUM_VARIANT_RE.match(masked[j]):
                lines.add(j + 1)
    return lines


def _rust_arm_body(line):
    """Drop the pattern of a Rust match arm: `Some(x) => body`.

    A variant pattern looks exactly like a call to the regex, so only the text
    after the arrow is scanned. A guard (`Some(x) if pred(x) =>`) keeps its
    calls, because those really are calls.
    """
    idx = line.find(RUST_ARM_ARROW)
    if idx < 0:
        return line
    guard = RUST_GUARD_RE.search(line[:idx])
    return line[guard.end():] if guard else line[idx + len(RUST_ARM_ARROW):]


def _parse_generic(fp):
    patterns = DEF_PATTERNS.get(fp.lang, [])
    if not patterns:
        _refs_only(fp)
        return
    masked = _strip_comments_strings(fp.lines, fp.lang)
    for i, line in enumerate(masked):
        kind = None
        name = None
        for rx, k in patterns:
            m = rx.match(line)
            if m:
                kind = k
                name = m.group(1)
                break
        if kind is None or name in KEYWORDS:
            continue
        end = _extent(fp.lines, i, fp.lang)
        body = "\n".join(fp.lines[i:end])[:config.MAX_BODY_CHARS]
        fp.symbols.append(Symbol(name, name, kind, i + 1, end,
                                 fp.lines[i].strip(), "", body))
    _qualify_nested(fp)
    definitions = {sym.start for sym in fp.symbols}
    variants = _enum_variant_lines(fp, masked)
    owners = _owner_map(fp.symbols)
    for i, masked_line in enumerate(masked, 1):
        if i in definitions or i in variants:
            continue
        line = _rust_arm_body(masked_line) if fp.lang == "rust" else masked_line
        owner = owners.get(i)
        class_qual = _class_qual(owner, fp.symbols)
        for match in CALL_RE.finditer(line):
            chain, bang = match.group(1), match.group(2)
            parts = [p for p in re.split(r"\s*(?:\.|::)\s*", chain.strip()) if p]
            if not parts:
                continue
            callee = parts[-1]
            if callee in KEYWORDS:
                continue
            kind = "macro" if bang else None
            if bang:
                # `name!(...)` is a macro invocation, not a call to a symbol.
                callee_qual = None
            elif len(parts) > 1:
                if parts[0] in RECEIVERS and class_qual:
                    callee_qual = class_qual + "." + ".".join(parts[1:])
                else:
                    callee_qual = ".".join(parts)
            elif class_qual and fp.lang not in NO_IMPLICIT_RECEIVER:
                # Ruby, PHP, Java and C++ bind a bare call inside a type to its
                # methods; JS and TS do not.
                callee_qual = "%s.%s" % (class_qual, callee)
            else:
                callee_qual = None
            fp.calls.append(Call(owner.qual if owner else None, callee,
                                 callee_qual, i, kind))


def _qualify_nested(fp):
    """Methods inside a class extent get the qual Class.method."""
    classes = [s for s in fp.symbols if s.kind in ("class", "type")]
    for sym in fp.symbols:
        if sym.kind not in ("function", "method"):
            continue
        outer = [c for c in classes if c.start < sym.start <= c.end]
        if outer:
            inner = min(outer, key=lambda c: c.end - c.start)
            sym.qual = "%s.%s" % (inner.qual, sym.name)


def _extent(lines, start, lang):
    cap = min(len(lines), start + config.MAX_EXTENT_LINES)
    if lang == "ruby":
        depth = 0
        for i in range(start, cap):
            s = lines[i].strip()
            if re.match(r"^(def|class|module|if|unless|while|for|case|begin)\b", s):
                depth += 1
            if s == "end":
                depth -= 1
                if depth <= 0:
                    return i + 1
        return start + 1
    depth = 0
    started = False
    in_str = None
    in_block = False
    for i in range(start, cap):
        line = lines[i]
        j = 0
        while j < len(line):
            ch = line[j]
            if in_block:
                if ch == "*" and j + 1 < len(line) and line[j + 1] == "/":
                    in_block = False
                    j += 2
                    continue
                j += 1
                continue
            if in_str:
                if ch == "\\":
                    j += 2
                    continue
                if ch == in_str:
                    in_str = None
                j += 1
                continue
            if ch == "/" and j + 1 < len(line) and line[j + 1] == "/":
                break
            if ch == "/" and j + 1 < len(line) and line[j + 1] == "*":
                in_block = True
                j += 2
                continue
            if ch in ('"', "'", "`"):
                in_str = ch
                j += 1
                continue
            if ch == "{":
                depth += 1
                started = True
            elif ch == "}":
                depth -= 1
            j += 1
        if started and depth <= 0:
            return i + 1
    return start + 1


def _refs_only(fp):
    for i, line in enumerate(fp.lines):
        for m in IDENT_RE.findall(line):
            if m not in KEYWORDS:
                fp.refs.append((m, i + 1))


# P8: markdown sections. ATX headings only (decision 1): setext underlines and
# YAML frontmatter are out — `---` is ambiguous between setext, frontmatter
# and thematic break. Fences (``` / ~~~) are tracked line by line, so a
# heading inside a code block is content, not a symbol.
_MD_FENCE_RE = re.compile(r"^ {0,3}(`{3,}|~{3,})")
_MD_ATX_RE = re.compile(r"^ {0,3}(#{1,6})[ \t]+(.*?)[ \t]*#*[ \t]*$")
_MD_LINK_RE = re.compile(r"!?\[([^\]]*)\]\([^)]*\)")
# Paired emphasis only: an unpaired `_` inside snake_case is not decoration.
_MD_EMPH_RES = (re.compile(r"\*\*([^*]+)\*\*"), re.compile(r"\*([^*]+)\*"),
                re.compile(r"__([^_]+)__"),
                re.compile(r"(?<!\w)_([^_]+)_(?!\w)"))


def _md_heading(line):
    """(level, text) for an ATX heading line, or None (no space after #,
    empty heading text — none of those is a heading)."""
    m = _MD_ATX_RE.match(line)
    if not m:
        return None
    text = m.group(2).strip()
    return (len(m.group(1)), text) if text else None


def _md_clean(text):
    """Heading text with markdown decoration stripped: links and images keep
    their label, backticks and paired emphasis are removed."""
    text = _MD_LINK_RE.sub(r"\1", text)
    text = text.replace("`", "")
    for rx in _MD_EMPH_RES:
        text = rx.sub(r"\1", text)
    return text.strip()


def _md_headings(lines):
    """(line, level, name, qual, sig) tuples for every ATX heading outside a
    fence, in file order. name/qual carry no dots (decision 2: a markdown
    heading is not a code qual); sig is the heading line verbatim."""
    out = []
    fence = None
    for i, line in enumerate(lines):
        fm = _MD_FENCE_RE.match(line)
        if fence is not None:
            # a closing fence repeats the opening character, at least as long
            if fm and fm.group(1)[0] == fence[0] and len(fm.group(1)) >= len(fence):
                fence = None
            continue
        if fm:
            fence = fm.group(1)
            continue
        h = _md_heading(line)
        if h:
            level, text = h
            name = _md_clean(text)
            if name:
                out.append((i + 1, level, name, name, line.strip()))
    return out


def _parse_markdown(fp):
    """One heading = one section symbol (P8 decisions 1-2).

    The extent runs from the heading line to the line before the next heading
    of the same or higher level (EOF when none) — a deeper heading belongs to
    its parent, never closes it. body is the section content capped at
    MAX_BODY_CHARS, mirroring the python parser: the extent is the true
    heading range, the body is what gets truncated. calls/refs stay empty —
    markdown has no call graph, so callers/callees/references never see it.
    """
    lines = fp.lines
    heads = _md_headings(lines)
    ends = [len(lines)] * len(heads)
    stack = []
    for idx, (start, level, _name, _qual, _sig) in enumerate(heads):
        while stack and level <= heads[stack[-1]][1]:
            ends[stack.pop()] = start - 1
        stack.append(idx)
    for idx, (start, _level, name, qual, sig) in enumerate(heads):
        body = "\n".join(lines[start - 1:ends[idx]])[:config.MAX_BODY_CHARS]
        fp.symbols.append(Symbol(name, qual, "section", start, ends[idx],
                                 sig, "", body))
