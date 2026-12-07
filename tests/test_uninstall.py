"""Smoke tests for uninstall.py: config surgery, process matching, flag
precedence, config-target selection, plugin-copy removal, and the robustness
guards."""

import contextlib
import importlib.util
import io
import os
import subprocess
import sys
import tarfile
import tempfile
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def _load():
    spec = importlib.util.spec_from_file_location(
        "uninstall", os.path.join(ROOT, "uninstall.py"))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


u = _load()

CONFIG = """{
  "mcp": {
    "servers": {
      "semantic-memory": {
        "type": "local",
        "command": ["/x/.venv/bin/python", "/x/run_mcp.py"]
      },
      "other": {"type": "local", "command": ["y"]}
    }
  },
  "plugins": [
    {"package": "./.opencode/plugins/semantic-memory", "options": {}},
    {"package": "./other-plugin"}
  ]
}
"""

GLOBAL_ENTRY = ('{"mcp": {"servers": {"semantic-memory": '
                '{"command": ["p", "run_mcp.py"]}}}}\n')


class TestConfigTargetSelection(unittest.TestCase):
    """main()'s config discovery: both file names OpenCode accepts, the
    global note, and --global gating."""

    def setUp(self):
        self.home = tempfile.mkdtemp()
        self.repo = tempfile.mkdtemp()

    def _run(self, extra=()):
        names = ("HOME", "GLOBAL_CONFIG", "ROOT", "REPO_CONFIG", "INDEX_CACHE")
        old = [getattr(u, n) for n in names]
        try:
            u.HOME = self.home
            u.GLOBAL_CONFIG = os.path.join(
                self.home, ".config", "opencode", "opencode.jsonc")
            u.ROOT = self.repo
            u.REPO_CONFIG = os.path.join(self.repo, ".opencode", "opencode.jsonc")
            u.INDEX_CACHE = os.path.join(self.repo, "cache")
            out = io.StringIO()
            argv = ["--dry-run", "--no-kill", "--keep-plugin", "--keep-python",
                    "--keep-indexes", "--keep-models", "--keep-memory"]
            with contextlib.redirect_stdout(out):
                u.main(argv + list(extra))
            return out.getvalue()
        finally:
            for name, value in zip(names, old):
                setattr(u, name, value)

    def _write(self, path, text=GLOBAL_ENTRY):
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w", encoding="utf-8") as fh:
            fh.write(text)

    def test_variants_helper(self):
        self.assertEqual(u.config_variants("/x/opencode.jsonc"),
                         ["/x/opencode.jsonc", "/x/opencode.json"])

    def test_global_note_without_flag(self):
        self._write(os.path.join(self.home, ".config", "opencode",
                                 "opencode.jsonc"))
        out = self._run()
        self.assertIn("note the global config lists semantic-memory too", out)

    def test_global_json_twin_targeted_with_flag(self):
        twin = os.path.join(self.home, ".config", "opencode", "opencode.json")
        self._write(twin)
        out = self._run(["--global"])
        self.assertIn("config %s" % twin, out)
        self.assertFalse(os.path.isfile(twin + ".uninstall-backup"))

    def test_repo_json_twin_targeted(self):
        twin = os.path.join(self.repo, ".opencode", "opencode.json")
        self._write(twin)
        out = self._run()
        self.assertIn("config %s" % twin, out)


class TestConfigSurgery(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp()
        self.path = os.path.join(self.dir, "opencode.jsonc")
        with open(self.path, "w", encoding="utf-8") as fh:
            fh.write(CONFIG)

    def test_removes_entry_and_plugin_keeps_neighbours(self):
        u.edit_config(self.path, apply=True)
        with open(self.path, encoding="utf-8") as fh:
            new = fh.read()
        self.assertNotIn("semantic-memory", new)
        self.assertIn("other", new)
        self.assertIn("other-plugin", new)
        self.assertTrue(u.balanced(new))
        self.assertTrue(os.path.isfile(self.path + ".uninstall-backup"))

    def test_dry_run_writes_nothing(self):
        u.edit_config(self.path, apply=False)
        with open(self.path, encoding="utf-8") as fh:
            self.assertEqual(fh.read(), CONFIG)
        self.assertFalse(os.path.isfile(self.path + ".uninstall-backup"))

    def test_commented_entry_is_ignored(self):
        text = '// "semantic-memory": {"x": 1}\n{"a": 2}\n'
        self.assertIsNone(u.find_key(text))

    def test_missing_file_skipped(self):
        u.edit_config(os.path.join(self.dir, "nope.jsonc"), apply=True)  # no raise


class TestServerMatching(unittest.TestCase):
    def test_matches_server_and_bridge(self):
        self.assertTrue(u._is_server_cmd(
            "/x/.venv/bin/python /x/run_mcp.py"))
        self.assertTrue(u._is_server_cmd(
            "python -m semantic_memory.bridge"))

    def test_rejects_unrelated(self):
        self.assertFalse(u._is_server_cmd("python -c run_mcp.py"))
        self.assertFalse(u._is_server_cmd("python editor.py notes"))
        self.assertFalse(u._is_server_cmd(""))

    def test_python_bin_filter(self):
        self.assertTrue(u._is_python_bin("/usr/bin/python3"))
        self.assertTrue(u._is_python_bin("python.exe"))
        self.assertFalse(u._is_python_bin("/usr/bin/vim"))

    @unittest.skipUnless(u.IS_WIN, "Windows native process lookup")
    def test_windows_detects_and_kills_stub(self):
        # End-to-end: a python process running a run_mcp.py stub must show up
        # in server_pids() and die from kill_pids().
        import subprocess
        import tempfile
        import time
        tmp = tempfile.mkdtemp()
        stub = os.path.join(tmp, "run_mcp.py")
        with open(stub, "w", encoding="utf-8") as fh:
            fh.write("import time\ntime.sleep(120)\n")
        proc = subprocess.Popen([sys.executable, stub])
        try:
            deadline = time.time() + 10
            found = []
            while time.time() < deadline:
                found = u.server_pids()
                if any(pid == proc.pid for pid, _ in found):
                    break
                time.sleep(0.2)
            self.assertTrue(any(pid == proc.pid for pid, _ in found),
                            "stub process not detected")
            u.kill_pids([(proc.pid, "")])
            proc.wait(timeout=10)
            self.assertIsNotNone(proc.poll())
        finally:
            if proc.poll() is None:
                proc.kill()


class TestFlagPrecedence(unittest.TestCase):
    def test_keep_memory_disables_purge_and_remove(self):
        # Same precedence as uninstall.sh: --keep-memory wins over --purge.
        args = u.build_parser().parse_args(["--purge", "--remove-memory",
                                            "--keep-memory", "--apply"])
        apply, purge, remove_memory = u.resolve_flags(args)
        self.assertTrue(apply)
        self.assertFalse(purge)
        self.assertFalse(remove_memory)

    def test_dry_run_overrides_apply(self):
        args = u.build_parser().parse_args(["--apply", "--dry-run"])
        apply, _, _ = u.resolve_flags(args)
        self.assertFalse(apply)

    def test_config_is_repeatable(self):
        args = u.build_parser().parse_args(["--config", "a.jsonc",
                                            "--config", "b.jsonc"])
        self.assertEqual(args.config, ["a.jsonc", "b.jsonc"])


class TestPluginMatching(unittest.TestCase):
    def test_exact_name_or_path_only(self):
        self.assertTrue(u.element_references('"semantic-memory"'))
        self.assertTrue(u.element_references(
            '{"package": "./.opencode/plugins/semantic-memory"}'))
        self.assertTrue(u.element_references('"@acme/semantic-memory"'))
        # A substring in the name is a different package.
        self.assertFalse(u.element_references('"my-semantic-memory-tool"'))
        self.assertFalse(u.element_references('"./other-plugin"'))
        # Option values never count: only the bare string or the package value.
        self.assertFalse(u.element_references(
            '{"package": "semantic-memory-tools", "options": {"note": "semantic-memory"}}'))
        self.assertFalse(u.element_references(
            '{"package": "other", "options": {"path": "x/semantic-memory"}}'))

    def test_nested_plugins_array_untouched(self):
        text = ('{\n'
                '  "experimental": {"plugins": ["semantic-memory"]},\n'
                '  "plugins": [{"package": "semantic-memory"}]\n'
                '}\n')
        new = u.strip_plugins(text)
        # The top-level entry is gone (array emptied); the nested array survives.
        self.assertNotIn('"package": "semantic-memory"', new)
        self.assertIn('"plugins": []', new)
        self.assertIn('"plugins": ["semantic-memory"]', new)
        self.assertTrue(u.balanced(new))

    def test_commented_plugins_array_ignored(self):
        text = '{\n  // "plugins": ["semantic-memory"]\n  "a": 1\n}\n'
        self.assertEqual(u.strip_plugins(text), text)


class TestRobustnessFixes(unittest.TestCase):
    def test_non_utf8_config_skipped(self):
        # A cp1252 config (legacy code page on Windows) must be skipped with a
        # note, not crash the run halfway through; the file stays untouched.
        d = tempfile.mkdtemp()
        path = os.path.join(d, "opencode.jsonc")
        raw = ('{\n  "mcp": {"servers": {"semantic-memory": {"command": ["café"]}}}\n}\n'
               ).encode("cp1252")
        with open(path, "wb") as fh:
            fh.write(raw)
        u.edit_config(path, apply=True)  # must not raise
        with open(path, "rb") as fh:
            self.assertEqual(fh.read(), raw)
        self.assertFalse(os.path.isfile(path + ".uninstall-backup"))

    def test_quoted_windows_paths_match(self):
        self.assertTrue(u._is_server_cmd('"C:\\Py\\run_mcp.py"'))
        self.assertTrue(u._is_server_cmd('"C:\\Py\\run_mcp.py" --flag'))
        self.assertTrue(u._is_server_cmd("C:\\Py\\run_mcp.py"))
        self.assertFalse(u._is_server_cmd('"C:\\Py\\editor.py"'))

    def test_running_inside(self):
        d = tempfile.mkdtemp()
        venv = os.path.join(d, ".venv")
        scripts = os.path.join(venv, "Scripts")
        os.makedirs(scripts)
        exe = os.path.join(scripts, "python.exe")
        with open(exe, "w", encoding="utf-8"):
            pass
        old = sys.executable
        try:
            sys.executable = exe
            self.assertTrue(u.running_inside(venv))
            sys.executable = os.path.join(d, "usr", "bin", "python3")
            self.assertFalse(u.running_inside(venv))
        finally:
            sys.executable = old

    def test_backup_memory_archives(self):
        d = tempfile.mkdtemp()
        mem = os.path.join(d, "memory")
        os.makedirs(mem)
        with open(os.path.join(mem, "a.md"), "w", encoding="utf-8") as fh:
            fh.write("# fact\n")
        dest = os.path.join(d, "m.tar.gz")
        u.backup_memory(mem, dest)
        self.assertTrue(os.path.isfile(dest))
        with tarfile.open(dest) as tar:
            self.assertIn("memory/a.md", tar.getnames())


class TestPluginCopyRemoval(unittest.TestCase):
    def test_find_plugin_copies_prunes_venv(self):
        home = tempfile.mkdtemp()
        target = os.path.join(".opencode", "plugins", "semantic-memory")
        for sub in (os.path.join("proj", "a"),
                    os.path.join("proj", "b", ".venv", "lib"),
                    os.path.join("proj", "c", "node_modules", "x")):
            os.makedirs(os.path.join(home, sub, target))
        old = u.HOME
        try:
            u.HOME = home
            copies = u.find_plugin_copies()
        finally:
            u.HOME = old
        self.assertEqual(copies, [os.path.join(home, "proj", "a", target)])

    def test_git_rm_forces_dirty_tracked_copy(self):
        if subprocess.run(["git", "--version"], capture_output=True).returncode != 0:
            self.skipTest("no git")
        repo = tempfile.mkdtemp()
        subprocess.run(["git", "init", "-q", repo], check=True, capture_output=True)
        rel = os.path.join(".opencode", "plugins", "semantic-memory")
        full = os.path.join(repo, *rel.split(os.sep))
        os.makedirs(full)
        index = os.path.join(full, "index.ts")
        with open(index, "w", encoding="utf-8") as fh:
            fh.write("export const a = 1;\n")
        ident = ["-c", "user.email=t@t", "-c", "user.name=t"]
        subprocess.run(["git", "-C", repo, "add", "-A"], check=True, capture_output=True)
        subprocess.run(["git", "-C", repo] + ident + ["commit", "-qm", "init"],
                       check=True, capture_output=True)
        # Dirty it: local modifications must not block the removal.
        with open(index, "w", encoding="utf-8") as fh:
            fh.write("export const a = 2;\n")
        old_root = u.ROOT
        try:
            u.ROOT = repo
            u.remove_plugin_copy(u.Plan(True), full)
        finally:
            u.ROOT = old_root
        self.assertFalse(os.path.exists(full))
        r = subprocess.run(["git", "-C", repo, "ls-files", "--", rel],
                           capture_output=True)
        self.assertEqual(r.stdout.strip(), b"")  # gone from the index too


if __name__ == "__main__":
    unittest.main()