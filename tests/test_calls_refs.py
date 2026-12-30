r"""Call graph and references: module-level calls and late definitions."""

import os
import sys
import tempfile
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

import embedstub  # noqa: E402

embedstub.install()

from semantic_memory import codeindex, db, search  # noqa: E402

MODULES = '''def helper():
    """Helper."""
    return 1


def main():
    """Entry point."""
    return helper()


main()
'''

REF = '''value = later()
'''

DEF = '''def later():
    """Defined after the file that uses it was indexed."""
    return 2
'''

# Python: a method reached through a receiver variable still resolves to the
# definition; comments and strings never become calls.
WALK = '''class SyncWalk:
    """Directory walker."""

    def handle_symlink(self, path):
        """Follow a symlink."""
        return self.visit(path)

    def visit(self, path):
        """Walk one directory."""
        # given(place) is a comment, not a call
        label = "walk(target)"
        return label


def run(path):
    """Entry point."""
    walker = SyncWalk()
    return walker.handle_symlink(path)
'''

# Rust: enum variants and match patterns are not calls, macro invocations are,
# and `self.method` is recorded as `SyncWalk.method`.
EVENTS = '''pub enum Event {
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


class CallsRefsTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.con = db.connect(os.path.join(self.tmp, "index.db"))
        for name, text in (("mods.py", MODULES), ("ref.py", REF),
                           ("definition.py", DEF), ("walk.py", WALK),
                           ("events.rs", EVENTS), ("panel.js", PANEL)):
            with open(os.path.join(self.tmp, name), "w", encoding="utf-8") as f:
                f.write(text)

    def tearDown(self):
        self.con.close()

    def index(self, *names):
        codeindex.index_paths(self.con, self.tmp,
                              [os.path.join(self.tmp, n) for n in names])

    def call_callees(self, file):
        return {(r[0], r[1]) for r in self.con.execute(
            "SELECT callee, kind FROM call WHERE file = ?", (file,)).fetchall()}

    def test_module_level_call_is_reported(self):
        self.index("mods.py")
        helpers = search.callers(self.con, "helper")
        self.assertIn("main", [c["qual"] for c in helpers])
        mains = search.callers(self.con, "main")
        self.assertTrue(any(c["qual"] is None and c["file"] == "mods.py"
                            for c in mains), mains)
        self.assertTrue(all(c["line"] for c in mains))

    def test_one_row_per_call_site(self):
        """A call inside a function is not listed twice (owned row + module duplicate)."""
        self.index("mods.py")
        helpers = search.callers(self.con, "helper")
        sites = [(c["file"], c["line"]) for c in helpers]
        self.assertEqual(len(sites), len(set(sites)), sites)
        owned = [c for c in helpers if c["qual"] == "main"]
        self.assertEqual(len(owned), 1, helpers)
        self.assertEqual(owned[0]["kind"], "function")

    def test_python_callees_carry_the_definition_site(self):
        """`walker.handle_symlink` resolves to the method, not to the call site."""
        self.index("walk.py")
        callees = search.callees(self.con, "run")
        by_name = {r["callee"]: r for r in callees}
        self.assertEqual(by_name["handle_symlink"]["file"], "walk.py")
        self.assertEqual(by_name["handle_symlink"]["line"], 4)
        self.assertEqual(by_name["handle_symlink"]["kind"], "function")
        self.assertEqual(by_name["SyncWalk"]["kind"], "class")

    def test_python_qualified_lookup_finds_self_calls(self):
        self.index("walk.py")
        sites = search.callers(self.con, "SyncWalk.visit")
        self.assertEqual([(s["file"], s["line"]) for s in sites],
                         [("walk.py", 6)])

    def test_python_comment_and_string_text_is_not_a_call(self):
        self.index("walk.py")
        self.assertEqual(self.call_callees("walk.py"),
                         {("visit", None), ("SyncWalk", None),
                          ("handle_symlink", None)})

    def test_rust_enum_variants_and_match_patterns_are_not_calls(self):
        self.index("events.rs")
        callees = self.call_callees("events.rs")
        for noise in ("Copy", "Moved", "given", "walk", "Event::Copy"):
            self.assertNotIn(noise, {name for name, _ in callees}, callees)
        self.assertIn(("visit", None), callees)
        self.assertIn(("handle_symlink", None), callees)

    def test_rust_macro_is_recorded_with_kind(self):
        self.index("events.rs")
        self.assertIn(("println", "macro"), self.call_callees("events.rs"))
        row = search.callees(self.con, "SyncWalk.visit")
        println = {r["callee"]: r for r in row}["println"]
        self.assertEqual(println["kind"], "macro")
        self.assertEqual(println["file"], "events.rs")

    def test_rust_self_call_is_resolved_to_the_impl(self):
        self.index("events.rs")
        sites = search.callers(self.con, "SyncWalk.visit")
        self.assertEqual([(s["file"], s["line"]) for s in sites],
                         [("events.rs", 14)])

    def test_old_generation_forces_reparse_and_clears_noisy_rows(self):
        """Rows written by an older parser are dropped, not carried forward."""
        self.index("events.rs")
        self.con.execute(
            "INSERT INTO call (sym_id, callee, file, line) VALUES (NULL, 'given', 'events.rs', 3)")
        db.meta_set(self.con, codeindex.PARSER_GEN_KEY, "1")
        self.con.commit()
        self.assertTrue(search.callers(self.con, "given"))
        files, _symbols, changed = codeindex.index_paths(
            self.con, self.tmp, [os.path.join(self.tmp, "events.rs")])
        self.assertEqual(["events.rs"], changed)
        self.assertEqual([], search.callers(self.con, "given"))
        self.assertIn(("println", "macro"), self.call_callees("events.rs"))

    def test_js_this_receiver_binds_to_the_class(self):
        """`this.row(...)` is recorded as `Panel.row`; a bare JS call is not."""
        self.index("panel.js")
        self.assertEqual([(s["file"], s["line"]) for s in
                          search.callers(self.con, "Panel.row")],
                         [("panel.js", 7)])
        self.assertEqual([], search.callers(self.con, "Panel.helper"))
        callees = {r["callee"]: r for r in search.callees(self.con, "Panel.render")}
        self.assertEqual(callees["row"]["line"], 10)
        self.assertEqual(callees["row"]["kind"], "method")
        # an external call has no definition in the index, so it keeps its call site
        self.assertEqual(callees["map"]["line"], 7)
        self.assertIsNone(callees["map"]["kind"])

    def test_rust_match_guard_keeps_the_calls_inside_it(self):
        self.index("events.rs")
        callees = self.call_callees("events.rs")
        names = {name for name, _ in callees}
        self.assertIn("pred", names)
        self.assertIn("copy", names)
        self.assertNotIn("Event::Copy", names, callees)

    def test_partial_rebuild_leaves_other_files_stale(self):
        """Only a full rebuild advances the stamp, so untouched files stay stale."""
        self.index("walk.py", "events.rs")
        db.meta_set(self.con, codeindex.PARSER_GEN_KEY, "1")
        self.con.commit()
        codeindex.index_paths(self.con, self.tmp,
                              [os.path.join(self.tmp, "walk.py")])
        self.assertEqual("1", db.meta_get(self.con, codeindex.PARSER_GEN_KEY))
        codeindex.index_root(self.con, self.tmp)
        self.assertEqual(codeindex.PARSER_GEN,
                         db.meta_get(self.con, codeindex.PARSER_GEN_KEY))


if __name__ == "__main__":
    unittest.main()
