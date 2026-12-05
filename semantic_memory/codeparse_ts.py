r"""Optional tree-sitter parsing for non-Python languages.

When the `tree-sitter` runtime and the language bindings are installed
(`pip install .[treesitter]`), definitions and call edges for JavaScript,
TypeScript, Go, Rust, Java, Kotlin, C/C++, Ruby and PHP come from the real
grammar: symbols are found by node type instead of regexes on the definition
line, call edges come from call nodes, and text inside comments or strings can
never become a call. Name uses outside calls are recorded as references, which
the heuristic parser does not do at all.

Kotlin is best-effort: its binding's grammar recovers some class declarations
into error nodes, so a class with a primary constructor can be missed while
its functions are still indexed. C# has no binding here and keeps the
heuristic parsing.

Without the dependency, or for a language whose binding is missing, `parse`
returns False and codeparse falls back to its heuristics, so every tool keeps
working with coarser output. codeindex folds `AVAILABLE` into PARSER_GEN, so
installing or removing the dependency rebuilds the index.
"""

import importlib
import os
from typing import NamedTuple

from . import config

try:
    import tree_sitter
except ImportError:  # optional dependency
    tree_sitter = None

#: True when the tree-sitter runtime is importable.
AVAILABLE = tree_sitter is not None

# language -> (module, attribute) exposing the grammar capsule.
_GRAMMARS = {
    "javascript": ("tree_sitter_javascript", "language"),
    "typescript": ("tree_sitter_typescript", "language_typescript"),
    "go": ("tree_sitter_go", "language"),
    "rust": ("tree_sitter_rust", "language"),
    "java": ("tree_sitter_java", "language"),
    "kotlin": ("tree_sitter_kotlin", "language"),
    "c": ("tree_sitter_c", "language"),
    "cpp": ("tree_sitter_cpp", "language"),
    "ruby": ("tree_sitter_ruby", "language"),
    "php": ("tree_sitter_php", "language_php"),
}

# Node types that declare a symbol -> symbol kind.
_DEFS = {
    "javascript": {
        "function_declaration": "function",
        "generator_function_declaration": "function",
        "class_declaration": "class",
        "abstract_class_declaration": "class",
        "method_definition": "method",
        "interface_declaration": "type",
        "type_alias_declaration": "type",
        "enum_declaration": "type",
    },
    "typescript": {
        "function_declaration": "function",
        "generator_function_declaration": "function",
        "class_declaration": "class",
        "abstract_class_declaration": "class",
        "method_definition": "method",
        "interface_declaration": "type",
        "type_alias_declaration": "type",
        "enum_declaration": "type",
        "internal_module": "type",
    },
    "go": {
        "function_declaration": "function",
        "method_declaration": "method",
        "type_spec": "type",
    },
    "rust": {
        "function_item": "function",
        "struct_item": "type",
        "enum_item": "type",
        "trait_item": "type",
        "impl_item": "type",
        "type_item": "type",
    },
    "java": {
        "class_declaration": "class",
        "interface_declaration": "class",
        "enum_declaration": "class",
        "record_declaration": "class",
        "annotation_type_declaration": "class",
        "method_declaration": "method",
        "constructor_declaration": "method",
    },
    "kotlin": {
        "class_declaration": "class",
        "object_declaration": "class",
        "function_declaration": "function",
    },
    "c": {
        "function_definition": "function",
        "struct_specifier": "type",
        "union_specifier": "type",
        "enum_specifier": "type",
        "type_definition": "type",
    },
    "cpp": {
        "function_definition": "function",
        "class_specifier": "class",
        "struct_specifier": "class",
        "enum_specifier": "class",
    },
    "ruby": {
        "method": "function",
        "singleton_method": "function",
        "class": "class",
        "module": "type",
    },
    "php": {
        "class_declaration": "class",
        "interface_declaration": "class",
        "trait_declaration": "class",
        "enum_declaration": "class",
        "method_declaration": "method",
        "function_definition": "function",
    },
}

# Node types that are a call site.
_CALLS = {
    "javascript": ("call_expression", "new_expression"),
    "typescript": ("call_expression", "new_expression"),
    "go": ("call_expression",),
    "rust": ("call_expression", "macro_invocation"),
    "java": ("method_invocation", "object_creation_expression"),
    "kotlin": ("call_expression",),
    "c": ("call_expression",),
    "cpp": ("call_expression",),
    "ruby": ("call",),
    "php": ("function_call_expression", "member_call_expression",
            "scoped_call_expression", "object_creation_expression"),
}

# Parameter containers: identifiers inside are declarations, not uses, and
# specifier nodes inside are uses of a type, not definitions (default values
# still count as calls).
_PARAMS = {
    "javascript": ("formal_parameters",),
    "typescript": ("formal_parameters",),
    "go": ("parameter_list", "parameter_declaration"),
    "rust": ("parameters", "parameter"),
    "java": ("formal_parameters", "formal_parameter", "receiver_parameter"),
    "kotlin": ("function_value_parameters", "value_parameters",
               "class_parameters", "parameter"),
    "c": ("parameter_list", "parameter_declaration"),
    "cpp": ("parameter_list", "parameter_declaration"),
    "ruby": ("method_parameters",),
    "php": ("formal_parameters",),
}

# Enum variant declarations: the variant names are not uses either.
_ENUM_ENTRIES = ("enum_variant", "enum_entry", "enum_constant")

# Languages where a plain `function` declaration inside a type is a method:
# their grammars reuse one node type for top-level functions and methods.
_METHOD_LANGS = ("kotlin", "ruby", "rust", "cpp")

# Node types recorded as name references (the `references` tool's table).
_REF_TYPES = ("identifier", "property_identifier", "field_identifier",
              "constant")

# Identifier node types when reading names off declarations and call targets.
# `this` / `self` count so receiver chains (`this.row`, `self.visit`) resolve;
# they are receiver keywords, not references (see codeparse.RECEIVERS).
# `namespace_identifier` is C++ (`util::run`), `name` is PHP's identifier node.
_IDENT_TYPES = ("identifier", "type_identifier", "field_identifier",
                "constant", "property_identifier", "namespace_identifier",
                "name", "this", "self")

# C/C++ type specifiers: only a definition (has a body list) declares a type;
# a bare mention like `struct Node *next` or `class Fwd;` does not.
_SPECIFIER_TYPES = ("struct_specifier", "union_specifier", "enum_specifier",
                    "class_specifier")
_SPECIFIER_BODIES = ("field_declaration_list", "enumerator_list",
                     "declaration_list")

_PRIVATE_NAME = "private_property_identifier"
_DESTRUCTOR_NAME = "destructor_name"
_DECLARATOR_WRAPPERS = ("function_declarator", "pointer_declarator",
                        "parenthesized_declarator", "reference_declarator")

_lang_cache = {}


def available():
    """Whether the tree-sitter runtime is importable."""
    return AVAILABLE


def parse(fp, text):
    """Extract symbols, calls and references with tree-sitter.

    Returns True when the file was handled, False when tree-sitter or the
    language binding is unavailable or broken: the caller then falls back to
    the heuristic parser.
    """
    if not AVAILABLE:
        return False
    if fp.lang not in _GRAMMARS:
        return False
    try:
        lang_obj = _language(fp.lang, fp.path)
        if lang_obj is None:
            return False
        tree = tree_sitter.Parser(lang_obj).parse(text.encode("utf-8", "replace"))
        _extract(fp, tree.root_node)
        return True
    except Exception:
        # A binding or ABI mismatch must not take the whole indexer down.
        return False


def _language(lang, path):
    """Cached grammar for a language; .tsx uses the TSX grammar."""
    tsx = lang == "typescript" and os.path.splitext(path)[1].lower() == ".tsx"
    key = (lang, tsx)
    if key in _lang_cache:
        return _lang_cache[key]
    module_name, attr = _GRAMMARS[lang]
    try:
        module = importlib.import_module(module_name)
        capsule = getattr(module, "language_tsx" if tsx else attr)()
        lang_obj = tree_sitter.Language(capsule)
    except (ImportError, AttributeError, TypeError, ValueError):
        lang_obj = None
    _lang_cache[key] = lang_obj
    return lang_obj


def _extract(fp, root):
    _walk(root, fp, fp.lang, _Frame(), 0)


def _walk(node, fp, lang, fr, depth):
    if depth > _MAX_DEPTH:
        return
    kind = _decl_kind(node, lang)
    if kind is not None and not fr.in_params:
        if _skip_spec_symbol(node, fr):
            # A bare `struct Foo;` mention, or the struct inside
            # `typedef struct Foo {...} Foo;` that the typedef already named.
            _walk_children(node, fp, lang, fr, depth + 1)
            return
        from . import codeparse  # lazy: codeparse imports this module

        name, name_node = _def_name(node, lang)
        if name is None or name in codeparse.KEYWORDS:
            # Anonymous or keyword-named declaration (a Kotlin companion
            # object, a stray keyword node): no symbol, keep looking inside.
            _walk_children(node, fp, lang, fr, depth + 1)
            return
        qual = fr.prefix + name
        # C/C++ out-of-line definitions carry the scope in the name:
        # `void ns::run()` is stored as ns.run, not a bare run.
        if lang in ("c", "cpp") and node.type == "function_definition":
            qn = _declarator_qualified_name(
                node.child_by_field_name("declarator"))
            if qn is not None:
                qual = ".".join(_qualified_parts(qn))
        if kind == "function" and fr.class_qual and lang in _METHOD_LANGS:
            kind = "method"
        start = node.start_point[0] + 1
        end = node.end_point[0] + 1
        fp.symbols.append(_make_symbol(fp, name, qual, kind, start, end))
        skips = fr.name_skips
        if name_node is not None:
            skips = skips + ((name_node.start_byte, name_node.end_byte),)
        inner_class = qual if kind in ("class", "type") else fr.class_qual
        _walk_children(node, fp, lang,
                       _Frame(qual + ".", inner_class, qual,
                              fr.skip_refs, fr.in_params, skips,
                              node.type == "type_definition"),
                       depth + 1)
        return
    elif node.type in _CALLS.get(lang, ()):
        _record_call(node, fp, lang, fr)
        _walk_children(node, fp, lang, fr, depth + 1)
        return
    elif node.type in _REF_TYPES:
        # Parameter declarations are not uses; default values still count as
        # calls above, and uses of a parameter in a body are separate nodes.
        if (not fr.skip_refs and not fr.in_params
                and not _in_ranges(fr.name_skips, node)):
            fp.refs.append((node.text.decode(), node.start_point[0] + 1))
        return
    child_skip = (fr.skip_refs or node.type in _ENUM_ENTRIES
                  or "import" in node.type
                  or "package" in node.type
                  or node.type in ("use_declaration",
                                   "namespace_use_declaration"))
    child_params = fr.in_params or node.type in _PARAMS.get(lang, ())
    child_prefix = fr.prefix
    if node.type in ("namespace_definition", "namespace_item"):
        parts = _namespace_parts(node)
        if parts:
            child_prefix = fr.prefix + ".".join(parts) + "."
    child_skips = fr.name_skips
    if lang in ("javascript", "typescript") and node.type == "arrow_function":
        child_skips = child_skips + _arrow_param_skips(node)
    _walk_children(node, fp, lang,
                   _Frame(child_prefix, fr.class_qual, fr.owner,
                          child_skip, child_params, child_skips,
                          fr.suppress_specs),
                   depth + 1)


def _walk_children(node, fp, lang, fr, depth):
    for child in node.named_children:
        _walk(child, fp, lang, fr, depth)


def _skip_spec_symbol(node, fr):
    """True for C/C++ specifiers that must not become a symbol of their own.

    A mention without a body (`struct Node *next`, `class Fwd;`) declares
    nothing, and the struct inside `typedef struct Foo {...} Foo;` is already
    named by the typedef that wraps it.
    """
    if node.type not in _SPECIFIER_TYPES:
        return False
    if fr.suppress_specs:
        return True
    return not any(c.type in _SPECIFIER_BODIES for c in node.named_children)


def _namespace_parts(node):
    """`namespace a::b {` -> ["a", "b"], `namespace util {` -> ["util"]."""
    for c in node.named_children:
        if c.type in ("namespace_identifier", "nested_namespace_specifier",
                      "qualified_identifier", "identifier", "type_identifier"):
            return [p for p in c.text.decode().split("::") if p]
    return []


def _arrow_param_skips(node):
    """Byte ranges of a lone `x => ...` parameter.

    Parenthesised parameters live in formal_parameters and are gated by
    in_params; a single unparenthesised parameter is a direct identifier
    child before the arrow instead.
    """
    ranges = []
    for c in node.children:
        if c.type == "=>":
            break
        if c.is_named and c.type == "identifier":
            ranges.append((c.start_byte, c.end_byte))
    return tuple(ranges)


def _first_named_of(node, types):
    for c in node.named_children:
        if c.type in types:
            return c
    return None


def _decl_kind(node, lang):
    """Symbol kind for a declaration node, or None.

    JS/TS `const f = () => {}` mirrors the heuristic's arrow-function rule:
    a named declaration whose value is a function is a function symbol.
    """
    if node.type == "variable_declarator" and lang in ("javascript",
                                                       "typescript"):
        val = node.child_by_field_name("value")
        if val is not None and val.type in ("arrow_function",
                                            "function_expression"):
            return "function"
        return None
    return _DEFS.get(lang, {}).get(node.type)


def _make_symbol(fp, name, qual, kind, start, end):
    from .codeparse import Symbol  # lazy: codeparse imports this module

    lines = fp.lines
    sig = lines[start - 1].strip() if 0 < start <= len(lines) else ""
    body = "\n".join(lines[start - 1:end])[:config.MAX_BODY_CHARS]
    return Symbol(name, qual, kind, start, end, sig, _doc(fp, start), body)


def _doc(fp, start):
    """Contiguous comment lines directly above a definition (up to 200 chars)."""
    lines = fp.lines
    out = []
    i = start - 2
    hash_doc = fp.lang not in ("c", "cpp")
    while i >= 0:
        s = lines[i].strip()
        if s.startswith(("//", "/*", "*")) or (hash_doc and s.startswith("#")):
            out.append(s)
            i -= 1
        else:
            break
    return "\n".join(reversed(out))[:200]


def _def_name(node, lang):
    """(name, name node) for a declaration node, or (None, None)."""
    nm = node.child_by_field_name("name")
    if nm is None:
        nm = node.child_by_field_name("declarator")  # C/C++ functions, typedefs
    if nm is None and node.type == "impl_item":
        nm = node.child_by_field_name("type")  # Rust `impl Foo`
    if nm is None:
        return None, None
    text = _name_text(nm)
    if not text:
        return None, None
    return text, nm


def _name_text(nm):
    t = nm.type
    if t in _IDENT_TYPES or t == _PRIVATE_NAME:
        return nm.text.decode().lstrip("#")
    if t == _DESTRUCTOR_NAME:
        return nm.text.decode().lstrip("~")
    if t in ("qualified_identifier", "scoped_identifier"):
        parts = _qualified_parts(nm)
        return parts[-1] if parts else None
    if t in _DECLARATOR_WRAPPERS:
        inner = nm.child_by_field_name("declarator")
        if inner is not None:
            return _name_text(inner)
        for c in nm.named_children:
            found = _name_text(c)
            if found:
                return found
        return None
    for c in _iter_descendants(nm):  # generic_type, patterns, wrappers
        if c.type in _IDENT_TYPES or c.type == _PRIVATE_NAME:
            return c.text.decode().lstrip("#")
    return None


def _iter_descendants(node):
    stack = list(node.named_children)
    while stack:
        n = stack.pop()
        yield n
        stack.extend(n.named_children)


def _declarator_qualified_name(dec, depth=0):
    """The `ns::run` of an out-of-line C/C++ definition, or None.

    Only names directly under the declarator chain count: a qualified name
    inside a parameter list (a default argument) is not the function's name.
    """
    if dec is None or depth > 6:
        return None
    if dec.type in ("qualified_identifier", "scoped_identifier"):
        return dec
    for c in dec.named_children:
        if c.type in ("parameter_list", "compound_statement"):
            continue
        found = _declarator_qualified_name(c, depth + 1)
        if found is not None:
            return found
    return None


def _in_ranges(ranges, node):
    for start, end in ranges:
        if start <= node.start_byte and node.end_byte <= end:
            return True
    return False


def _qualified_parts(node):
    """`std::mem::size_of` -> ["std", "mem", "size_of"]."""
    if node.type == "nested_namespace_specifier":
        return [p for p in node.text.decode().split("::") if p]
    parts = []
    for c in node.named_children:
        if c.type in _IDENT_TYPES:
            parts.append(c.text.decode())
        elif c.type == _DESTRUCTOR_NAME:
            parts.append(c.text.decode().lstrip("~"))
        elif c.type in ("qualified_identifier", "scoped_identifier"):
            parts.extend(_qualified_parts(c))
    return parts


def _selector_parts(node):
    """Go `a.b.C` -> ["a", "b", "C"] across nested selectors."""
    parts = []
    for c in node.named_children:
        if c.type in _IDENT_TYPES:
            parts.append(c.text.decode())
        elif c.type == "selector_expression":
            parts.extend(_selector_parts(c))
    return parts


def _ident_chain(node):
    """Kotlin `x.y.z` navigation chain -> ["x", "y", "z"]."""
    parts = []
    for c in node.named_children:
        if c.type in _IDENT_TYPES:
            parts.append(c.text.decode())
        elif c.type == "navigation_expression":
            parts.extend(_ident_chain(c))
    return parts


def _call_parts(node, lang):
    """(identifier chain, kind or None) for a call node."""
    t = node.type
    if t == "call_expression":
        if lang == "kotlin":
            # Kotlin calls carry no fields: the target is the first named
            # child before the value arguments.
            targets = [c for c in node.named_children
                       if c.type != "value_arguments"]
            if not targets:
                return None, None
            return _fn_parts(targets[0], lang)
        return _fn_parts(node.child_by_field_name("function"), lang)
    if t == "new_expression":
        return _fn_parts(node.child_by_field_name("constructor"), lang)
    if t == "object_creation_expression":  # Java `new B()`, PHP `new Store()`
        # Java exposes the class via a `type` field; PHP has no fields and
        # carries the class name as its first named child.
        nm = (node.child_by_field_name("name")
              or node.child_by_field_name("type")
              or _first_named_of(node, _IDENT_TYPES))
        if nm is None:
            return None, None
        return _fn_parts(nm, lang)
    if t == "method_invocation":  # Java, chained across objects
        parts = []
        cur = node
        while cur is not None and cur.type == "method_invocation":
            nm = cur.child_by_field_name("name")
            if nm is not None:
                parts.insert(0, nm.text.decode())
            cur = cur.child_by_field_name("object")
        if cur is not None and cur.type in _IDENT_TYPES:
            parts.insert(0, cur.text.decode())
        return (parts, None) if parts else (None, None)
    if t == "macro_invocation":  # Rust `name!(...)`
        for c in node.named_children:
            if c.type in _IDENT_TYPES:
                return [c.text.decode()], "macro"
            if c.type in ("scoped_identifier", "qualified_identifier"):
                return _qualified_parts(c), "macro"
        return None, None
    if t == "call":  # Ruby
        return _ruby_call(node)
    if t == "function_call_expression":  # PHP `foo()`, no name field
        nm = (node.child_by_field_name("name")
              or _first_named_of(node, _IDENT_TYPES))
        return ([nm.text.decode()], None) if nm is not None else (None, None)
    if t == "member_call_expression":  # PHP `$obj->m()` / `Store::m()`
        nm = node.child_by_field_name("name")
        obj = node.child_by_field_name("object")
        if nm is None:
            return None, None
        parts = [nm.text.decode()]
        if obj is not None and obj.type in _IDENT_TYPES:
            parts.insert(0, obj.text.decode())
        return parts, None
    if t == "scoped_call_expression":  # PHP `Store::top()`
        nm = node.child_by_field_name("name")
        scope = node.child_by_field_name("scope")
        if nm is None or scope is None:
            return None, None
        return [scope.text.decode(), nm.text.decode()], None
    return None, None


def _fn_parts(fn, lang):
    """Identifier chain of a call target node, e.g. `a.b.c` -> [a, b, c]."""
    if fn is None:
        return None, None
    t = fn.type
    if t in _IDENT_TYPES or t == _PRIVATE_NAME:
        return [fn.text.decode().lstrip("#")], None
    if t == "member_expression":  # JS/TS
        parts = []
        cur = fn
        while cur is not None and cur.type == "member_expression":
            prop = cur.child_by_field_name("property")
            if prop is not None:
                parts.insert(0, prop.text.decode().lstrip("#"))
            cur = cur.child_by_field_name("object")
        if cur is not None and cur.type in _IDENT_TYPES:
            parts.insert(0, cur.text.decode())
        parts = [p for p in parts if p]
        return (parts, None) if parts else (None, None)
    if t == "field_expression":  # C/C++ `o.m`, Rust `self.m`
        fld = fn.child_by_field_name("field")
        if fld is None:
            return None, None
        obj = (fn.child_by_field_name("object")
               or fn.child_by_field_name("argument"))
        if obj is None:
            # Rust carries the receiver as a plain child, not a field.
            for c in fn.named_children:
                if (c.start_byte, c.end_byte) != (fld.start_byte,
                                                  fld.end_byte):
                    obj = c
                    break
        base, _ = _fn_parts(obj, lang)
        return (base or []) + [fld.text.decode().lstrip("#")], None
    if t in ("qualified_identifier", "scoped_identifier"):
        return _qualified_parts(fn), None
    if t == "selector_expression":  # Go
        return _selector_parts(fn), None
    if t == "navigation_expression":  # Kotlin
        return _ident_chain(fn), None
    for c in _iter_descendants(fn):  # turbofish, parens, wrappers
        if c.type in _IDENT_TYPES or c.type == _PRIVATE_NAME:
            return [c.text.decode().lstrip("#")], None
    return None, None


def _ruby_call(node):
    """Ruby call node: method name plus a static receiver chain.

    Only calls with an argument list count, matching the heuristic parser's
    `name(...)` rule. A non-identifier receiver (`@x.fetch`) drops the
    receiver, so the bare name picks up the enclosing type like before.
    """
    kids = node.named_children
    args_at = None
    for i, c in enumerate(kids):
        if c.type in ("argument_list", "arguments"):
            args_at = i
            break
    if args_at is None:
        return None, None
    callee = None
    callee_idx = -1
    for i, c in enumerate(kids[:args_at]):
        if c.type == "identifier":
            callee = c
            callee_idx = i
    if callee is None:
        return None, None
    parts = [callee.text.decode()]
    idx = callee_idx - 1
    while idx >= 0:
        c = kids[idx]
        if c.type in ("identifier", "constant"):
            parts.insert(0, c.text.decode())
            idx -= 1
        elif c.type in (".", "&."):
            idx -= 1
        else:
            break
    return parts, None


def _record_call(node, fp, lang, fr):
    from . import codeparse  # lazy: codeparse imports this module

    parts, kind = _call_parts(node, lang)
    if not parts:
        return
    callee = parts[-1]
    if not callee or callee in codeparse.KEYWORDS:
        return
    if kind == "macro":
        # `name!(...)` is a macro invocation, not a call to a symbol.
        callee_qual = None
    elif parts[0] in codeparse.RECEIVERS and fr.class_qual:
        callee_qual = fr.class_qual + "." + ".".join(parts[1:])
    elif len(parts) > 1:
        callee_qual = ".".join(parts)
    elif fr.class_qual and lang not in codeparse.NO_IMPLICIT_RECEIVER:
        # Ruby, PHP, Java, Kotlin, Rust and C++ bind a bare call inside a
        # type to its methods; JS and TS do not.
        callee_qual = "%s.%s" % (fr.class_qual, callee)
    else:
        callee_qual = None
    fp.calls.append(codeparse.Call(fr.owner, callee, callee_qual,
                                   node.start_point[0] + 1, kind))


class _Frame(NamedTuple):
    """Per-node walk state: name scope, enclosing type, owner, ref gating."""

    prefix: str = ""
    class_qual: str | None = None
    owner: str | None = None
    skip_refs: bool = False
    in_params: bool = False
    name_skips: tuple = ()
    suppress_specs: bool = False


_MAX_DEPTH = 400