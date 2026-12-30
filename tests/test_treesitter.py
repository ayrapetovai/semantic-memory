r"""Optional tree-sitter parsing (P2.1).

With the `treesitter` extra installed, non-Python code files are parsed by
the real grammar instead of the line heuristics. These tests pin both paths:

- grammar path (skipped when a binding is missing): per-language symbols,
  call edges and references, on the same fixtures the call-graph tests use;
- dispatch path (runs everywhere): Python never goes through tree-sitter,
  C# has no binding, the heuristics still answer when the dependency is
  absent, and the parser stamp flips with availability.
"""

import json
import os
import shutil
import sys
import tempfile
import unittest
from unittest import mock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

import embedstub  # noqa: E402

embedstub.install()

from semantic_memory import (  # noqa: E402
    codeindex, codeparse, codeparse_ts, db, mcp_server, search,
)


def _grammars_ready():
    """Whether every grammar binding codeparse_ts declares can load."""
    if not codeparse_ts.AVAILABLE:
        return False
    probes = [(lang, "probe." + lang) for lang in sorted(codeparse_ts._GRAMMARS)]
    probes.append(("typescript", "probe.tsx"))
    return all(codeparse_ts._language(lang, path) is not None
               for lang, path in probes)


def _symbol_map(fp):
    return {s.qual: s.kind for s in fp.symbols}


def _call_set(fp):
    return {(c.qual, c.callee, c.callee_qual, c.line, c.kind) for c in fp.calls}


# Rust: enum variants and match patterns are not calls, macro invocations are,
# and `self.method` is recorded as `SyncWalk.method`.
RUST = '''pub enum Event {
    Copy(Place),
    Moved(Place),
}

pub struct SyncWalk {
    depth: usize,
}

impl SyncWalk {
    pub fn handle_symlink(&mut self, path: &Path) -> Result<()> {
        // given(place) is a comment, not a call
        let msg = "walk(target)";
        self.visit(path)
    }

    fn visit(&mut self, path: &Path) -> Result<()> {
        match path.kind() {
            Event::Copy(p) if pred(p) => copy(p),
            Event::Moved(p) => move_it(p),
        }
        println!("done");
        Ok(())
    }
}

pub fn run() {
    let mut walk = SyncWalk { depth: 0 };
    walk.handle_symlink(&Path::new("x"));
}
'''

# JS: `this.row` binds to the class, a bare call does not.
PANEL = '''export class Panel {
  constructor(opts) {
    this.opts = opts;
  }

  render(items) {
    // helper(item) is a comment, not a call
    return items.map(i => this.row(i));
  }

  row(item) {
    return helper(item);
  }
}

function helper(item) {
  return item.name;
}
'''

CIRCLE = '''export interface Shape {
    area(): number;
}

export type Size = number;

export class Circle implements Shape {
    constructor(public r: number) {}
    area(): number {
        return Math.PI * this.r * this.r;
    }
}

export const make = (r: number): Circle => new Circle(r);
'''

TSX = '''import React from "react";

export const App = () => {
    return <div className="app">hi</div>;
};

export function Layout() {
    return <span>layout</span>;
}
'''

GO_SRC = '''package main

type Server struct {
    addr string
}

func (s *Server) Start() {
    s.listen()
}

func (s *Server) listen() {
    helper()
}

func helper() {}
'''

JAVA_SRC = '''package com.example;

class Store {
    private Repo repo;

    public void load() {
        repo.fetch();
        this.reset();
        helper();
    }

    public void reset() {}
}
'''

CPP_SRC = '''#include "util.h"

namespace util {
    void run() {
        helper();
    }
}

namespace a::b {
    void deep() {}
}

void util::run2() {
    other();
}

class Widget {
public:
    void draw() {
        render();
    }
};

class Fwd;

struct Point { int x; };
'''

C_SRC = '''#include <stdio.h>

typedef struct Point {
    int x;
} Point;

struct Node {
    struct Node *next;
};

int add(int a, int b) {
    return a + b;
}

void ns_helper() {
    struct Point p;
    printf("hi");
}
'''

RUBY_SRC = '''module Helpers
  def format(x)
    x.to_s
  end
end

class Store
  def top
    Store.find(1)
  end

  def load
    fetch(2)
    @cache.fetch(3)
  end
end
'''

PHP_SRC = '''<?php

namespace App;

use Foo\\Bar;

class Store {
    public function top() {
        return Bar::make(1);
    }

    public function load() {
        $this->reset();
        helper(2);
        return new Repo();
    }

    private function reset() {}
}

function helper($x) {}
'''

# Kotlin is best-effort: a class with a primary constructor can be recovered
# into an error node by the grammar, so only the functions are pinned.
KOTLIN_SRC = '''package com.example

import kotlin.math.max

class Config(val name: String) {
    fun load(): Int {
        return max(1, 2)
    }
}

object Helper {
    fun run() {
        helper()
    }
}

fun helper() {}
'''

CSHARP_SRC = '''using System;

namespace App {
    public class Store {
        public void Load() {
            Console.WriteLine("hi");
        }

        public void Reset() {}
    }
}
'''

PYMOD = '''def helper():
    """Helper."""
    return 1


def main():
    """Entry point."""
    return helper()
'''


@unittest.skipUnless(_grammars_ready(), "tree-sitter grammars not installed")
class TreeSitterParsingTest(unittest.TestCase):
    """Symbols, call edges and references from the real grammar."""

    def test_rust_methods_macros_and_enum_noise(self):
        fp = codeparse.parse("events.rs", RUST)
        self.assertEqual(fp.lang, "rust")
        syms = _symbol_map(fp)
        self.assertEqual(syms.get("Event"), "type")
        self.assertEqual(syms.get("SyncWalk.handle_symlink"), "method")
        self.assertEqual(syms.get("SyncWalk.visit"), "method")
        self.assertEqual(syms.get("run"), "function")
        calls = _call_set(fp)
        # `self.visit` binds to the impl's type.
        self.assertIn(("SyncWalk.handle_symlink", "visit", "SyncWalk.visit",
                       14, None), calls)
        # Macro invocations are calls, but never resolve to a symbol.
        self.assertIn(("SyncWalk.visit", "println", None, 22, "macro"), calls)
        # A receiver variable keeps its own name as the qualifier.
        self.assertIn(("run", "handle_symlink", "walk.handle_symlink",
                       29, None), calls)
        # Enum variants, match patterns and comment/string text are not calls.
        callees = {name for _, name, _, _, _ in calls}
        for noise in ("Copy", "Moved", "given", "walk", "target"):
            self.assertNotIn(noise, callees)

    def test_javascript_this_binds_to_the_class(self):
        fp = codeparse.parse("panel.js", PANEL)
        self.assertEqual(fp.lang, "javascript")
        syms = _symbol_map(fp)
        self.assertEqual(syms.get("Panel"), "class")
        self.assertEqual(syms.get("Panel.constructor"), "method")
        self.assertEqual(syms.get("Panel.render"), "method")
        self.assertEqual(syms.get("Panel.row"), "method")
        self.assertEqual(syms.get("helper"), "function")
        calls = _call_set(fp)
        # `this.row` resolves to the class; a bare call does not (JS and TS
        # have no implicit receiver).
        self.assertIn(("Panel.render", "row", "Panel.row", 8, None), calls)
        self.assertIn(("Panel.row", "helper", None, 12, None), calls)
        # Member calls keep the receiver chain.
        self.assertIn(("Panel.render", "map", "items.map", 8, None), calls)
        # The comment on line 7 never became a call.
        self.assertNotIn(7, {line for _, _, _, line, _ in calls})

    def test_references_are_recorded_for_non_python(self):
        fp = codeparse.parse("panel.js", PANEL)
        names = {name for name, _ in fp.refs}
        # Uses are references; the definition names are not.
        self.assertIn("helper", names)
        self.assertIn("item", names)

    def test_typescript_arrow_and_interface_symbols(self):
        fp = codeparse.parse("circle.ts", CIRCLE)
        self.assertEqual(fp.lang, "typescript")
        syms = _symbol_map(fp)
        self.assertEqual(syms.get("Shape"), "type")
        self.assertEqual(syms.get("Size"), "type")
        self.assertEqual(syms.get("Circle"), "class")
        self.assertEqual(syms.get("Circle.area"), "method")
        # `export const make = (r) => ...` is a function symbol.
        self.assertEqual(syms.get("make"), "function")

    def test_tsx_uses_the_tsx_grammar(self):
        fp = codeparse.parse("app.tsx", TSX)
        self.assertEqual(fp.lang, "typescript")
        syms = _symbol_map(fp)
        self.assertEqual(syms.get("App"), "function")
        self.assertEqual(syms.get("Layout"), "function")

    def test_go_methods_and_selector_calls(self):
        fp = codeparse.parse("server.go", GO_SRC)
        self.assertEqual(fp.lang, "go")
        syms = _symbol_map(fp)
        self.assertEqual(syms.get("Server"), "type")
        self.assertEqual(syms.get("Start"), "method")
        self.assertEqual(syms.get("listen"), "method")
        calls = _call_set(fp)
        self.assertIn(("Start", "listen", "s.listen", 8, None), calls)
        self.assertIn(("listen", "helper", None, 12, None), calls)

    def test_java_implicit_receiver_and_this(self):
        fp = codeparse.parse("Store.java", JAVA_SRC)
        self.assertEqual(fp.lang, "java")
        syms = _symbol_map(fp)
        self.assertEqual(syms.get("Store"), "class")
        self.assertEqual(syms.get("Store.load"), "method")
        self.assertEqual(syms.get("Store.reset"), "method")
        calls = _call_set(fp)
        self.assertIn(("Store.load", "fetch", "repo.fetch", 7, None), calls)
        self.assertIn(("Store.load", "reset", "Store.reset", 8, None), calls)
        # A bare call inside a class binds to the class (unlike JS and TS).
        self.assertIn(("Store.load", "helper", "Store.helper", 9, None), calls)

    def test_cpp_namespaces_and_out_of_line_definitions(self):
        fp = codeparse.parse("widget.cpp", CPP_SRC)
        self.assertEqual(fp.lang, "cpp")
        syms = _symbol_map(fp)
        self.assertEqual(syms.get("util.run"), "function")    # namespace prefix
        self.assertEqual(syms.get("a.b.deep"), "function")    # nested namespace
        self.assertEqual(syms.get("util.run2"), "function")   # `void util::run2()`
        self.assertEqual(syms.get("Widget"), "class")
        self.assertEqual(syms.get("Widget.draw"), "method")
        # A forward declaration declares nothing.
        self.assertNotIn("Fwd", syms)
        calls = _call_set(fp)
        self.assertIn(("Widget.draw", "render", "Widget.render", 20, None), calls)

    def test_cpp_doc_comment_becomes_symbol_doc(self):
        fp = codeparse.parse("doc.cpp",
                             "// Runs the helper.\nvoid run() {\n    helper();\n}\n")
        runs = [s for s in fp.symbols if s.qual == "run"]
        self.assertEqual(runs[0].doc, "// Runs the helper.")

    def test_c_typedef_declares_the_type_once(self):
        fp = codeparse.parse("point.c", C_SRC)
        self.assertEqual(fp.lang, "c")
        quals = [s.qual for s in fp.symbols]
        # `typedef struct Point {...} Point;` declares Point once, and the
        # `struct Point p;` mention inside ns_helper declares nothing.
        self.assertEqual(quals.count("Point"), 1)
        self.assertIn("Node", quals)  # a struct with a body is a type
        self.assertEqual(_symbol_map(fp).get("add"), "function")

    def test_ruby_methods_and_static_receivers(self):
        fp = codeparse.parse("store.rb", RUBY_SRC)
        self.assertEqual(fp.lang, "ruby")
        syms = _symbol_map(fp)
        self.assertEqual(syms.get("Helpers"), "type")
        self.assertEqual(syms.get("Helpers.format"), "method")
        self.assertEqual(syms.get("Store"), "class")
        self.assertEqual(syms.get("Store.load"), "method")
        calls = _call_set(fp)
        # A static receiver is kept; a bare call binds to the enclosing class.
        self.assertIn(("Store.top", "find", "Store.find", 9, None), calls)
        self.assertIn(("Store.load", "fetch", "Store.fetch", 13, None), calls)
        # `@cache.fetch(3)` drops the non-identifier receiver, so the bare
        # name still binds to the class like the heuristic parser did.
        self.assertIn(("Store.load", "fetch", "Store.fetch", 14, None), calls)
        # A receiver call without arguments (`x.to_s`) is not a call site.
        self.assertNotIn("to_s", {name for _, name, _, _, _ in calls})

    def test_php_static_and_member_calls(self):
        fp = codeparse.parse("store.php", PHP_SRC)
        self.assertEqual(fp.lang, "php")
        syms = _symbol_map(fp)
        self.assertEqual(syms.get("Store"), "class")
        self.assertEqual(syms.get("Store.top"), "method")
        self.assertEqual(syms.get("Store.reset"), "method")
        self.assertEqual(syms.get("helper"), "function")
        calls = _call_set(fp)
        self.assertIn(("Store.top", "make", "Bar.make", 9, None), calls)
        self.assertIn(("Store.load", "reset", "Store.reset", 13, None), calls)
        self.assertIn(("Store.load", "helper", "Store.helper", 14, None), calls)
        # `new Repo()` inside a class binds like a bare call.
        self.assertIn(("Store.load", "Repo", "Store.Repo", 15, None), calls)

    def test_kotlin_functions_are_indexed(self):
        fp = codeparse.parse("config.kt", KOTLIN_SRC)
        self.assertEqual(fp.lang, "kotlin")
        funcs = {s.qual for s in fp.symbols if s.kind in ("function", "method")}
        self.assertIn("helper", funcs)
        self.assertTrue(any(c.callee == "helper" for c in fp.calls))


class ParserDispatchTest(unittest.TestCase):
    """Behaviour that must hold with or without the tree-sitter extra."""

    def test_python_still_uses_the_ast_parser(self):
        fp = codeparse.parse("mods.py", PYMOD)
        self.assertEqual(fp.lang, "python")
        docs = {s.name: s.doc for s in fp.symbols}
        self.assertEqual(docs.get("helper"), "Helper.")
        self.assertEqual(docs.get("main"), "Entry point.")
        # tree-sitter never handles python: the dispatch goes straight to ast.
        self.assertFalse(codeparse_ts.parse(fp, PYMOD))

    def test_python_result_is_independent_of_tree_sitter(self):
        with mock.patch.object(codeparse_ts, "AVAILABLE", False):
            fp = codeparse.parse("mods.py", PYMOD)
        self.assertEqual({s.qual for s in fp.symbols}, {"helper", "main"})

    def test_csharp_keeps_the_heuristic_parser(self):
        hand = codeparse.FileParse("store.cs", "csharp", CSHARP_SRC.splitlines())
        self.assertFalse(codeparse_ts.parse(hand, CSHARP_SRC))
        self.assertEqual(hand.symbols, [])
        fp = codeparse.parse("store.cs", CSHARP_SRC)
        self.assertEqual(fp.lang, "csharp")
        self.assertIn("Load", {s.name for s in fp.symbols})

    def test_without_the_dependency_heuristics_still_answer(self):
        with mock.patch.object(codeparse_ts, "AVAILABLE", False):
            self.assertFalse(codeparse_ts.available())
            fp = codeparse.parse("panel.js", PANEL)
            self.assertEqual(fp.lang, "javascript")
            quals = {s.qual for s in fp.symbols}
            self.assertIn("Panel", quals)
            self.assertIn("Panel.render", quals)
            # The heuristic parser records no references for non-Python files.
            self.assertEqual(fp.refs, [])
            # And the tree-sitter entry point declines instead of raising.
            hand = codeparse.FileParse("panel.js", "javascript",
                                       PANEL.splitlines())
            self.assertFalse(codeparse_ts.parse(hand, PANEL))
            self.assertEqual(hand.symbols, [])

    def test_parser_gen_reflects_the_optional_dependency(self):
        expected = "3-ts" if codeparse_ts.AVAILABLE else "3"
        self.assertEqual(codeindex.PARSER_GEN, expected)

    def test_index_stats_reports_the_parser_mode(self):
        con = db.connect(":memory:")
        try:
            with mock.patch.object(codeparse_ts, "available", return_value=False):
                text = mcp_server.call_tool(con, "index_stats", {})
            self.assertIn("parser: heuristics", text)
            self.assertIn("install .[treesitter]", text)
            with mock.patch.object(codeparse_ts, "available", return_value=True):
                data = json.loads(mcp_server.call_tool(
                    con, "index_stats", {"format": "json"}))
            self.assertEqual("tree-sitter", data["parser"])
        finally:
            con.close()


@unittest.skipUnless(_grammars_ready(), "tree-sitter grammars not installed")
class CallGraphIntegrationTest(unittest.TestCase):
    """Parsed call edges feed callers/callees/references end to end."""

    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.con = db.connect(os.path.join(self.tmp, "index.db"))
        for name, text in (("panel.js", PANEL), ("events.rs", RUST)):
            with open(os.path.join(self.tmp, name), "w", encoding="utf-8") as f:
                f.write(text)

    def tearDown(self):
        self.con.close()
        shutil.rmtree(self.tmp, ignore_errors=True)

    def index_fixtures(self):
        codeindex.index_paths(self.con, self.tmp, [
            os.path.join(self.tmp, n) for n in ("panel.js", "events.rs")])

    def test_js_call_graph_resolves_this_and_bare_calls(self):
        self.index_fixtures()
        rows = search.callers(self.con, "Panel.row")
        self.assertEqual([(r["file"], r["line"]) for r in rows],
                         [("panel.js", 8)])
        render = {r["callee"]: r
                  for r in search.callees(self.con, "Panel.render")}
        # `this.row` points at the method definition, not the call site.
        self.assertEqual((render["row"]["file"], render["row"]["line"],
                          render["row"]["kind"]), ("panel.js", 11, "method"))
        row_calls = {r["callee"]: r
                     for r in search.callees(self.con, "Panel.row")}
        # The bare `helper` call resolves to the top-level function.
        self.assertEqual((row_calls["helper"]["file"],
                          row_calls["helper"]["line"],
                          row_calls["helper"]["kind"]),
                         ("panel.js", 16, "function"))

    def test_rust_receiver_calls_resolve_to_methods(self):
        self.index_fixtures()
        rows = search.callers(self.con, "SyncWalk.visit")
        self.assertEqual([(r["file"], r["line"]) for r in rows],
                         [("events.rs", 14)])

    def test_references_work_for_non_python(self):
        self.index_fixtures()
        refs = search.references(self.con, "helper")
        self.assertEqual([(r["file"], r["line"]) for r in refs],
                         [("panel.js", 12)])


if __name__ == "__main__":
    unittest.main()