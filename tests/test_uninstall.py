"""Smoke tests for uninstall.py: config surgery, process matching, flag precedence."""

import importlib.util
import os
import sys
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


if __name__ == "__main__":
    unittest.main()