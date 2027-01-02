r"""P17: the shared embedding daemon — protocol, lifecycle, client wiring.

The socket protocol runs for real (loopback TCP, NDJSON); the model side is
a stub with float32-exact deterministic vectors (in-process servers) or the
P12 fake hook (subprocess daemons, no fastembed import, no VRAM). No test
loads a real model, and every daemon a test spawns is stopped in tearDown.
"""

import array
import json
import os
import shutil
import signal
import socket
import sys
import tempfile
import threading
import time
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

from semantic_memory import config, embed, embed_daemon, fakevec  # noqa: E402

DIM = 8


def _stub_vec(t):
    """Deterministic stub vector — multiples of 1/16, exact in float32."""
    seed = sum(ord(c) for c in t)
    return [float((seed + 31 * i) % 16) / 16.0 for i in range(DIM)]


def _stub_model():
    class M:
        def embed(self, texts, batch_size=32):
            return [_stub_vec(t) for t in texts]
    return M()


def _expected(texts):
    return [_stub_vec(t) for t in texts]


def _quantized(vecs):
    """What the client hands back: the daemon packs float32, so the
    expected values go through the same float32 rounding."""
    return [list(array.array("f", v)) for v in vecs]


def _raw(st, obj, timeout=5):
    """One RPC over a fresh connection (a hello takes a lease, a ping
    with token does not); returns the response dict or None."""
    sock = socket.create_connection((st.get("host") or "127.0.0.1",
                                     int(st["port"])), timeout=timeout)
    try:
        f = sock.makefile("rwb")
        f.write((json.dumps(obj) + "\n").encode("utf-8"))
        f.flush()
        line = f.readline()
        return json.loads(line.decode("utf-8")) if line else None
    finally:
        sock.close()


class DaemonTestBase(unittest.TestCase):
    ENV_KEYS = ("SEMANTIC_MEMORY_EMBED_DEVICE",
                "SEMANTIC_MEMORY_EMBED_CUDA_DEVICE",
                "SEMANTIC_MEMORY_EMBED_FAKE",
                "SEMANTIC_MEMORY_EMBED_DAEMON_DIR",
                "SEMANTIC_MEMORY_EMBED_DAEMON_IDLE_MINUTES",
                "SEMANTIC_MEMORY_EMBED_DAEMON_IDLE_SECONDS",
                "SEMANTIC_MEMORY_EMBED_DAEMON_SPAWN_TIMEOUT",
                "XDG_CACHE_HOME")

    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="sm-daemon-")
        self._saved_env = {k: os.environ.get(k) for k in self.ENV_KEYS}
        self._saved_client = embed_daemon._client
        embed_daemon._client = None
        self._servers = []
        # embedstub.install() (import-time, six earlier test modules) sets
        # FAKE=1 suite-wide; embed.embed() would short-circuit to fakevec
        # before reaching the daemon. House pattern (test_embed_ephemeral):
        # pop in setUp; the spawn tests re-set it for their child daemons.
        os.environ.pop("SEMANTIC_MEMORY_EMBED_FAKE", None)
        os.environ["SEMANTIC_MEMORY_EMBED_DAEMON_DIR"] = self.tmp

    def tearDown(self):
        for srv in self._servers:
            srv.stop()
        # stop every daemon the test spawned (best effort — the short idle
        # setting in the spawn tests also self-heals a leak)
        st = embed_daemon._read_state(self.tmp)
        if st is not None:
            try:
                _raw(st, {"op": "stop", "token": st["token"]}, timeout=2)
            except OSError:
                pass
        embed_daemon._client = self._saved_client
        for k, v in self._saved_env.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _server(self, **kw):
        kw.setdefault("model", _stub_model())
        kw.setdefault("provider", "StubExecutionProvider")
        kw.setdefault("state_dir", self.tmp)
        kw.setdefault("idle_minutes", -1)  # never: tests poll after close
        kw.setdefault("idle_seconds", -1)  # P18 traffic timer off unless a
        # test opts in — the suite must stay deterministic
        srv = embed_daemon.DaemonServer(**kw)
        info = srv.start()
        self._servers.append(srv)
        return srv, info


class DaemonProtocolTest(DaemonTestBase):
    def test_hello_embed_roundtrip(self):
        srv, info = self._server()
        c = embed_daemon.DaemonClient(state_dir=self.tmp)
        self.assertEqual(_expected(["alpha", "beta"]),
                         c.embed(["alpha", "beta"]))
        self.assertEqual("StubExecutionProvider (daemon)", c.provider_label())
        self.assertEqual(config.MODEL_NAME, c._info["model"])
        self.assertEqual(DIM, c._info["dim"])
        self.assertEqual(info["pid"], c._info["pid"])
        c.close()

    def test_ping_reports_leases(self):
        srv, info = self._server()
        st = embed_daemon._read_state(self.tmp)
        c = embed_daemon.DaemonClient(state_dir=self.tmp)
        c.ensure()
        resp = _raw(st, {"op": "ping", "token": info["token"]})
        self.assertTrue(resp["ok"])
        self.assertEqual(1, resp["leases"])
        c.close()
        deadline = time.time() + 3
        while time.time() < deadline:
            resp = _raw(st, {"op": "ping", "token": info["token"]})
            if resp["leases"] == 0:
                break
            time.sleep(0.05)
        self.assertEqual(0, resp["leases"])

    def test_embed_requires_hello(self):
        srv, info = self._server()
        st = embed_daemon._read_state(self.tmp)
        resp = _raw(st, {"op": "embed", "id": 1, "texts": ["x"]})
        self.assertFalse(resp["ok"])
        self.assertIn("hello", resp["error"])

    def test_bad_token_refused(self):
        srv, info = self._server()
        st = embed_daemon._read_state(self.tmp)
        resp = _raw(st, {"op": "hello", "token": "wrong", "pid": 0})
        self.assertFalse(resp["ok"])
        self.assertIn("token", resp["error"])

    def test_stop_op_shuts_down(self):
        srv, info = self._server()
        st = embed_daemon._read_state(self.tmp)
        resp = _raw(st, {"op": "stop", "token": info["token"]})
        self.assertTrue(resp["ok"])
        # The ack precedes the shutdown (handler comment): poll for
        # completion — an immediate check races the handler thread (the
        # first full-suite run caught exactly that flake)
        deadline = time.time() + 5
        while (time.time() < deadline
               and not (srv._stopping.is_set()
                        and embed_daemon._read_state(self.tmp) is None)):
            time.sleep(0.05)
        self.assertTrue(srv._stopping.is_set())
        self.assertIsNone(embed_daemon._read_state(self.tmp))
        # the log line is written before the shutdown event, so by the
        # time _stopping is set it is guaranteed to be in the log (the
        # 2027-01-02 probes caught it racing the main thread's exit)
        with open(embed_daemon.log_path(self.tmp), encoding="utf-8") as f:
            self.assertIn("daemon down", f.read())

    def test_idle_exit_after_last_lease(self):
        srv, info = self._server(idle_minutes=0.02)  # 1.2 s
        c = embed_daemon.DaemonClient(state_dir=self.tmp)
        c.ensure()
        c.embed(["x"])
        c.close()
        # Event-first, not file-first: stop() unlinks the state and logs
        # "daemon down" before setting _stopping (the process must not
        # die mid-teardown), so the event firing proves both the exit
        # and the gone state. Polling the file and then asserting the
        # event raced teardown under suite IO load (probed 2027-01-02,
        # ~1 run in 10; the race sits between the two asserts, not in
        # the timer, so a wider window could not help).
        self.assertTrue(srv._stopping.wait(15))
        self.assertIsNone(embed_daemon._read_state(self.tmp))

    def test_zero_idle_exits_on_last_release(self):
        # owner decision 2027-01-02: MCP-like lifecycle — at the last
        # lease release the daemon exits at once (0 = immediate)
        srv, info = self._server(idle_minutes=0)
        c = embed_daemon.DaemonClient(state_dir=self.tmp)
        c.ensure()
        c.embed(["x"])
        c.close()
        # Same event-first shape as the grace test; the immediate exit
        # lands in milliseconds, 5 s is a generous bound.
        self.assertTrue(srv._stopping.wait(5))
        self.assertIsNone(embed_daemon._read_state(self.tmp))

    def test_negative_idle_never_exits(self):
        srv, info = self._server(idle_minutes=-1)
        c = embed_daemon.DaemonClient(state_dir=self.tmp)
        c.ensure()
        c.embed(["x"])
        c.close()
        time.sleep(0.3)  # room for a (wrong) immediate exit to happen
        self.assertFalse(srv._stopping.is_set())
        self.assertIsNotNone(embed_daemon._read_state(self.tmp))

    def test_traffic_idle_exits_after_last_embed(self):
        # P18: the traffic timer fires even with a live lease — the card
        # comes back between work bursts; the next index op respawns
        srv, info = self._server(idle_seconds=0.3)
        c = embed_daemon.DaemonClient(state_dir=self.tmp)
        c.ensure()
        c.embed(["x"])
        self.assertTrue(srv._stopping.wait(5))
        self.assertIsNone(embed_daemon._read_state(self.tmp))

    def test_traffic_idle_reset_by_new_embed(self):
        srv, info = self._server(idle_seconds=0.6)
        c = embed_daemon.DaemonClient(state_dir=self.tmp)
        c.ensure()
        c.embed(["x"])
        time.sleep(0.3)
        c.embed(["y"])  # resets the timer past the first deadline
        self.assertFalse(srv._stopping.is_set())
        self.assertTrue(srv._stopping.wait(5))

    def test_traffic_idle_negative_disables(self):
        srv, info = self._server(idle_seconds=-1)
        c = embed_daemon.DaemonClient(state_dir=self.tmp)
        c.ensure()
        c.embed(["x"])
        time.sleep(0.3)
        self.assertFalse(srv._stopping.is_set())
        self.assertIsNotNone(embed_daemon._read_state(self.tmp))

    def test_model_mismatch_refused(self):
        srv, info = self._server(model_name="other/model")
        st = embed_daemon._read_state(self.tmp)
        c = embed_daemon.DaemonClient(state_dir=self.tmp)
        with self.assertRaises(embed_daemon.DaemonError) as ctx:
            c._connect(st)
        self.assertIn("other/model", str(ctx.exception))

    def test_status_strings(self):
        c = embed_daemon.DaemonClient(state_dir=self.tmp)
        self.assertEqual("not running", c.status())
        srv, info = self._server()
        s = c.status()
        self.assertIn("alive", s)
        self.assertIn("pid %d" % os.getpid(), s)
        st = embed_daemon._read_state(self.tmp)
        st["port"] = 1  # nothing listens there any more
        embed_daemon._write_state(st, self.tmp)
        self.assertIn("stale", c.status())

    def test_generator_model_probe(self):
        # fastembed's embed() is a generator; the startup dimension probe
        # must not subscript it (the stub and fake models return lists)
        class GenModel:
            def embed(self, texts, batch_size=32):
                return iter([_stub_vec(t) for t in texts])

        srv = embed_daemon.DaemonServer(
            model=GenModel(), provider="GenExecutionProvider",
            state_dir=self.tmp, idle_minutes=-1)
        info = srv.start()
        self._servers.append(srv)
        self.assertEqual(DIM, info["dim"])
        c = embed_daemon.DaemonClient(state_dir=self.tmp)
        self.assertEqual(_expected(["x"]), c.embed(["x"]))
        c.close()

    def test_daemon_key_includes_the_device(self):
        os.environ.pop("SEMANTIC_MEMORY_EMBED_CUDA_DEVICE", None)
        k0 = embed_daemon.daemon_key()
        os.environ["SEMANTIC_MEMORY_EMBED_CUDA_DEVICE"] = "1"
        self.assertNotEqual(k0, embed_daemon.daemon_key())


class DaemonSpawnTest(DaemonTestBase):
    def setUp(self):
        super().setUp()
        # spawned daemons run the P12 fake hook (no fastembed, no VRAM) and
        # idle-exit quickly, so a leak cannot outlive the test
        os.environ["SEMANTIC_MEMORY_EMBED_FAKE"] = "1"
        os.environ["SEMANTIC_MEMORY_EMBED_DAEMON_IDLE_MINUTES"] = "0.05"

    def test_spawn_serves_fake_vectors(self):
        c = embed_daemon.DaemonClient(state_dir=self.tmp)
        c.ensure()
        texts = ["hello world", "привет мир"]
        self.assertEqual(_quantized(fakevec.embed(texts)), c.embed(texts))
        self.assertEqual("FAKEExecutionProvider (daemon)", c.provider_label())
        c.close()

    def test_respawn_after_kill(self):
        c = embed_daemon.DaemonClient(state_dir=self.tmp)
        c.ensure()
        pid1 = embed_daemon._read_state(self.tmp)["pid"]
        self.assertEqual(_quantized(fakevec.embed(["one"])), c.embed(["one"]))
        c.close()
        os.kill(pid1, getattr(signal, "SIGTERM", 15))
        time.sleep(0.3)
        # the stale state sends the next embed through the respawn path
        self.assertEqual(_quantized(fakevec.embed(["two"])), c.embed(["two"]))
        pid2 = embed_daemon._read_state(self.tmp)["pid"]
        self.assertNotEqual(pid1, pid2)
        c.close()

    def test_embed_retries_after_daemon_death(self):
        # The daemon dies under an OPEN client connection (no close() this
        # time — stop, crash): the client retries within the same call
        # (fresh ensure → stale state → respawn) instead of degrading one
        # embed() to None and respawn-ing only on the next call
        c = embed_daemon.DaemonClient(state_dir=self.tmp)
        c.ensure()
        pid1 = embed_daemon._read_state(self.tmp)["pid"]
        self.assertEqual(_quantized(fakevec.embed(["one"])), c.embed(["one"]))
        os.kill(pid1, getattr(signal, "SIGTERM", 15))
        time.sleep(0.3)
        self.assertEqual(_quantized(fakevec.embed(["two"])), c.embed(["two"]))
        pid2 = embed_daemon._read_state(self.tmp)["pid"]
        self.assertNotEqual(pid1, pid2)
        c.close()

    def test_concurrent_spawn_yields_one_daemon(self):
        clients = []
        pids = []

        def work():
            c = embed_daemon.DaemonClient(state_dir=self.tmp)
            c.ensure()
            clients.append(c)
            pids.append(embed_daemon._read_state(self.tmp)["pid"])

        ts = [threading.Thread(target=work) for _ in range(2)]
        for t in ts:
            t.start()
        for t in ts:
            t.join(90)
        self.assertEqual(2, len(pids))
        self.assertEqual(pids[0], pids[1])
        st = embed_daemon._read_state(self.tmp)
        resp = _raw(st, {"op": "ping", "token": st["token"]})
        self.assertEqual(2, resp["leases"])  # one daemon served both clients
        for c in clients:
            c.close()


class DaemonSpawnPolicyTest(DaemonTestBase):
    """P18: only index-creation calls may spawn a missing daemon."""

    def setUp(self):
        super().setUp()
        os.environ["SEMANTIC_MEMORY_EMBED_DEVICE"] = "daemon"
        self._saved_spawn = embed_daemon._spawn_process
        self.spawned = {"hit": False}

        def _guard(state_dir):
            self.spawned["hit"] = True
            raise embed_daemon.DaemonError("spawn guarded by the test")

        embed_daemon._spawn_process = _guard

    def tearDown(self):
        embed_daemon._spawn_process = self._saved_spawn
        super().tearDown()

    def test_query_side_embed_does_not_spawn(self):
        self.assertIsNone(embed.embed(["x"], spawn=False))
        self.assertFalse(self.spawned["hit"])
        self.assertIsNone(embed_daemon._read_state(self.tmp))

    def test_index_side_embed_may_spawn(self):
        self.assertIsNone(embed.embed(["x"]))  # degrades via the guard
        self.assertTrue(self.spawned["hit"])

    def test_client_embed_without_spawn_raises(self):
        c = embed_daemon.DaemonClient(state_dir=self.tmp)
        with self.assertRaises(embed_daemon.DaemonError):
            c.embed(["x"], allow_spawn=False)
        self.assertFalse(self.spawned["hit"])
        self.assertIsNone(embed_daemon._read_state(self.tmp))


class DaemonWiringTest(DaemonTestBase):
    def setUp(self):
        super().setUp()
        os.environ["SEMANTIC_MEMORY_EMBED_DEVICE"] = "daemon"
        # A spawn here means the in-process daemon was not discoverable —
        # fail fast with a clear message instead of building a real model
        # under test (the 2027-01-02 first run did exactly that: two 120 s
        # spawn timeouts and a real-model daemon in the default cache).
        self._saved_spawn = embed_daemon._spawn_process

        def _no_spawn(state_dir):
            raise AssertionError(
                "wiring test reached the spawn path — the in-process "
                "daemon was not discoverable in %s" % state_dir)

        embed_daemon._spawn_process = _no_spawn

    def tearDown(self):
        embed_daemon._spawn_process = self._saved_spawn
        super().tearDown()

    def test_active_routes_to_the_daemon_client(self):
        srv, info = self._server()
        m = embed._active()
        self.assertIsInstance(m, embed_daemon.DaemonClient)
        self.assertEqual(_expected(["alpha", "beta"]),
                         embed.embed(["alpha", "beta"]))

    def test_provider_and_status_surfaces(self):
        self.assertIsNone(embed.provider())  # before the first hello
        srv, info = self._server()
        embed.embed(["x"])
        self.assertEqual("StubExecutionProvider (daemon)", embed.provider())
        s = embed.daemon_status()
        self.assertIn("alive", s)
        self.assertIn("pid %d" % os.getpid(), s)

    def test_daemon_status_before_use(self):
        self.assertEqual("not running", embed.daemon_status())

    def test_daemon_status_none_outside_mode(self):
        os.environ["SEMANTIC_MEMORY_EMBED_DEVICE"] = "auto"
        self.assertIsNone(embed.daemon_status())

    def test_device_kwargs_reject_daemon(self):
        with self.assertRaises(ValueError) as ctx:
            embed._device_kwargs()
        self.assertIn("embed_daemon", str(ctx.exception))
        with self.assertRaises(ValueError):
            embed.model()

    def test_embed_degrades_to_none_on_daemon_failure(self):
        # owner contract (probed 2027-01-02): a daemon failure must not
        # raise through search/MCP — embed() returns None instead
        saved = embed_daemon.DaemonClient.embed

        def _boom(self, texts, batch_size=None, allow_spawn=True):
            raise embed_daemon.DaemonError("daemon connection lost: probe")

        embed_daemon.DaemonClient.embed = _boom
        try:
            self.assertIsNone(embed.embed(["x"]))
        finally:
            embed_daemon.DaemonClient.embed = saved


if __name__ == "__main__":
    unittest.main()
