r"""P15: the ephemeral VRAM window — RAM master at rest, GPU only while indexing.

fastembed is stubbed via sys.modules (the test_embed_device.py idiom), so no
real runtime is touched: the tests pin the at-rest kwargs, the window
lifecycle (build on first embed inside, drop on the outermost close, rebuild
on the next window), the sticky degrade when the CUDA EP cannot load, the
threshold that keeps tiny runs on the CPU master, the P12 fake-hook bypass
and the stats/text surfaces.

SEMANTIC_MEMORY_EMBED_FAKE is popped in setUp: embedstub.install() turns it
on process-wide at import in most test modules (the test_fakevec.py pattern),
and the window lifecycle needs the real embed() path.
"""

import os
import shutil
import sys
import tempfile
import types
import unittest
from unittest import mock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

from semantic_memory import codeindex, config, db, embed, search  # noqa: E402


def _fake_fastembed(cuda_provider="CUDAExecutionProvider", build_fail=False):
    """A fastembed stub that records every TextEmbedding construction.

    `cuda_provider` is what a cuda=True construction reports (the silent
    CPU fallback P10 warned about); `build_fail` raises at cuda construction
    only — the EP cannot load while the CPU master stays fine, the real
    failure shape. state counts builds, splits them cuda vs CPU and keeps
    the (cuda, provider) tag of the most recent construction.
    """
    fake = types.ModuleType("fastembed")
    state = {"builds": 0, "cuda_builds": 0, "last_tag": None,
             "last_cuda_kwargs": None}

    class FakeTE:
        def __init__(self, **kwargs):
            state["builds"] += 1
            cuda = bool(kwargs.get("cuda"))
            if cuda:
                state["cuda_builds"] += 1
            if build_fail and cuda:
                raise OSError("cublasLt64_13.dll missing")
            prov = cuda_provider if cuda else "CPUExecutionProvider"
            state["last_tag"] = (cuda, prov)
            if cuda:
                state["last_cuda_kwargs"] = {k: v for k, v in kwargs.items()
                                             if k != "model_name"}
            self.model = types.SimpleNamespace(
                model=types.SimpleNamespace(
                    get_providers=lambda: [prov]))

        def embed(self, texts, batch_size=None):
            return [[0.125] * 4 for _ in texts]

    fake.TextEmbedding = FakeTE
    return fake, state


class _EphemeralCase(unittest.TestCase):
    """Save/restore of every piece of embed state the window touches."""

    def setUp(self):
        self._saved_model = embed._model
        self._saved_gpu = embed._gpu_model
        self._saved_degraded = embed._gpu_degraded
        self._saved_device = os.environ.get("SEMANTIC_MEMORY_EMBED_DEVICE")
        self._saved_cuda_device = os.environ.get("SEMANTIC_MEMORY_EMBED_CUDA_DEVICE")
        self._saved_fake = os.environ.get("SEMANTIC_MEMORY_EMBED_FAKE")
        self._saved_fastembed = sys.modules.get("fastembed")
        embed._model = None
        embed._gpu_model = None
        embed._gpu_degraded = False
        os.environ.pop("SEMANTIC_MEMORY_EMBED_FAKE", None)
        # hermetic: the pinned-index test sets it explicitly; an ambient
        # value (a real deployment may export one) must not leak in
        os.environ.pop("SEMANTIC_MEMORY_EMBED_CUDA_DEVICE", None)

    def tearDown(self):
        embed._model = self._saved_model
        embed._gpu_model = self._saved_gpu
        embed._gpu_degraded = self._saved_degraded
        if self._saved_device is None:
            os.environ.pop("SEMANTIC_MEMORY_EMBED_DEVICE", None)
        else:
            os.environ["SEMANTIC_MEMORY_EMBED_DEVICE"] = self._saved_device
        if self._saved_cuda_device is None:
            os.environ.pop("SEMANTIC_MEMORY_EMBED_CUDA_DEVICE", None)
        else:
            os.environ["SEMANTIC_MEMORY_EMBED_CUDA_DEVICE"] = self._saved_cuda_device
        if self._saved_fake is None:
            os.environ.pop("SEMANTIC_MEMORY_EMBED_FAKE", None)
        else:
            os.environ["SEMANTIC_MEMORY_EMBED_FAKE"] = self._saved_fake
        if self._saved_fastembed is None:
            sys.modules.pop("fastembed", None)
        else:
            sys.modules["fastembed"] = self._saved_fastembed

    def _use(self, setting="ephemeral", **fake_kwargs):
        """Install the fastembed stub and the device setting."""
        fake, state = _fake_fastembed(**fake_kwargs)
        sys.modules["fastembed"] = fake
        os.environ["SEMANTIC_MEMORY_EMBED_DEVICE"] = setting
        return state


class EphemeralWindowTest(_EphemeralCase):

    def test_ephemeral_master_builds_on_cpu(self):
        state = self._use()
        embed.model()
        # the at-rest master is the RAM tenant: CPU providers, no cuda kwarg
        self.assertEqual((False, "CPUExecutionProvider"), state["last_tag"])
        self.assertEqual("CPUExecutionProvider", embed.provider())

    def test_outside_window_embeds_on_the_master(self):
        state = self._use()
        vecs = embed.embed(["def a(): pass"])
        self.assertEqual([[0.125] * 4], vecs)
        self.assertEqual(1, state["builds"])
        self.assertEqual(0, state["cuda_builds"])
        self.assertIsNone(embed._gpu_model)
        self.assertEqual("idle", embed.gpu_status())

    def test_window_builds_gpu_and_close_drops_it(self):
        state = self._use()
        with embed.vram_window():
            vecs = embed.embed(["def a(): pass"])
            self.assertEqual([[0.125] * 4], vecs)
            self.assertEqual(1, state["cuda_builds"])
            self.assertIsNotNone(embed._gpu_model)
            self.assertEqual("loaded", embed.gpu_status())
        self.assertIsNone(embed._gpu_model)
        self.assertEqual("idle", embed.gpu_status())
        # the next window rebuilds — VRAM stays free at rest, and a
        # window-only run never pays the ~1.8 GB CPU master build either
        with embed.vram_window():
            embed.embed(["def b(): pass"])
            self.assertEqual(2, state["cuda_builds"])
        self.assertEqual(2, state["builds"])
        self.assertIsNone(embed._model)

    def test_window_session_rides_the_pinned_device(self):
        # SEMANTIC_MEMORY_EMBED_CUDA_DEVICE reaches the window's CUDA build
        # as fastembed's device_id option; the at-rest master stays CPU
        os.environ["SEMANTIC_MEMORY_EMBED_CUDA_DEVICE"] = "1"
        state = self._use()
        with embed.vram_window():
            embed.embed(["x"])
        self.assertEqual({"cuda": True, "device_id": 1},
                         state["last_cuda_kwargs"])

    def test_nested_window_drops_on_the_outermost_close(self):
        state = self._use()
        with embed.vram_window():
            with embed.vram_window():
                embed.embed(["x"])
                self.assertEqual("loaded", embed.gpu_status())
            # the inner close is not the outermost: the session stays
            self.assertEqual("loaded", embed.gpu_status())
            self.assertIsNotNone(embed._gpu_model)
        self.assertIsNone(embed._gpu_model)
        self.assertEqual(1, state["cuda_builds"])  # built once, no rebuild

    def test_window_exception_still_drops_the_session(self):
        self._use()
        with self.assertRaises(RuntimeError):
            with embed.vram_window():
                embed.embed(["x"])
                raise RuntimeError("embedding exploded")
        self.assertIsNone(embed._gpu_model)
        self.assertEqual("idle", embed.gpu_status())

    def test_silent_cpu_fallback_degrades_stickily(self):
        # fastembed constructs "successfully" on CPU under a cuda request —
        # the provider check must catch it, not hold a CPU session as GPU
        state = self._use(cuda_provider="CPUExecutionProvider")
        vecs = None
        with embed.vram_window():
            vecs = embed.embed(["x"])  # served by the CPU master fallback
        self.assertTrue(embed._gpu_degraded)
        self.assertEqual("degraded", embed.gpu_status())
        self.assertEqual([[0.125] * 4], vecs)
        self.assertEqual(1, state["cuda_builds"])   # one GPU attempt...
        self.assertEqual(2, state["builds"])        # ...plus the master build
        # sticky: later windows never retry the GPU, no extra builds
        with embed.vram_window():
            embed.embed(["y"])
        self.assertEqual(1, state["cuda_builds"])
        self.assertEqual(2, state["builds"])

    def test_unloadable_ep_degrades_stickily(self):
        state = self._use(build_fail=True)
        vecs = None
        with embed.vram_window():
            vecs = embed.embed(["x"])
        self.assertTrue(embed._gpu_degraded)
        self.assertEqual("degraded", embed.gpu_status())
        self.assertEqual([[0.125] * 4], vecs)  # the master served it
        self.assertEqual(1, state["cuda_builds"])
        self.assertEqual(2, state["builds"])

    def test_non_ephemeral_modes_ignore_the_window(self):
        state = self._use("auto")
        with embed.vram_window():
            embed.embed(["x"])
        # the window bookkeeping runs, but routing never touches the GPU
        self.assertEqual(0, state["cuda_builds"])
        self.assertEqual(1, state["builds"])
        self.assertIsNone(embed.gpu_status())
        self.assertEqual("auto", embed.mode())

    def test_fake_hook_bypasses_the_window(self):
        # P12 invariant: SEMANTIC_MEMORY_EMBED_FAKE short-circuits before
        # any model routing — the window lifecycle stays invisible to it
        state = self._use()
        os.environ["SEMANTIC_MEMORY_EMBED_FAKE"] = "1"
        with embed.vram_window():
            vecs = embed.embed(["def a(): pass"])
        self.assertEqual(0, state["builds"])  # fastembed never touched
        self.assertEqual(64, len(vecs[0]))    # fakevec dims
        self.assertEqual(vecs, embed.embed(["def a(): pass"]))

    def test_mode_normalizes(self):
        self._use("ephemeral")
        os.environ["SEMANTIC_MEMORY_EMBED_DEVICE"] = "  EPHEMERAL "
        self.assertEqual("ephemeral", embed.mode())
        os.environ.pop("SEMANTIC_MEMORY_EMBED_DEVICE", None)
        self.assertEqual("auto", embed.mode())

    def test_unknown_setting_message_lists_all_four(self):
        self._use("tpu")
        with self.assertRaises(ValueError) as ctx:
            embed.model()
        msg = str(ctx.exception)
        for value in ("auto", "cpu", "cuda", "ephemeral"):
            self.assertIn(value, msg)


class EphemeralStatsTest(_EphemeralCase):

    def setUp(self):
        super().setUp()
        self.tmp = tempfile.mkdtemp(prefix="sm-ephemeral-")
        self.con = db.connect(os.path.join(self.tmp, "index.db"))

    def tearDown(self):
        self.con.close()
        super().tearDown()

    def test_stats_reports_mode_and_gpu_state(self):
        os.environ["SEMANTIC_MEMORY_EMBED_DEVICE"] = "ephemeral"
        st = search.stats(self.con, freshness=False)
        self.assertEqual("ephemeral", st["embedMode"])
        self.assertEqual("idle", st["embedGpu"])
        # loaded inside a window, degraded after a failed EP
        embed._gpu_model = object()
        st = search.stats(self.con, freshness=False)
        self.assertEqual("loaded", st["embedGpu"])
        embed._gpu_model = None
        embed._gpu_degraded = True
        st = search.stats(self.con, freshness=False)
        self.assertEqual("degraded", st["embedGpu"])

    def test_stats_gpu_keys_are_none_outside_ephemeral(self):
        os.environ["SEMANTIC_MEMORY_EMBED_DEVICE"] = "auto"
        st = search.stats(self.con, freshness=False)
        self.assertEqual("auto", st["embedMode"])
        self.assertIsNone(st["embedGpu"])
        os.environ["SEMANTIC_MEMORY_EMBED_DEVICE"] = "cpu"
        st = search.stats(self.con, freshness=False)
        self.assertEqual("cpu", st["embedMode"])
        self.assertIsNone(st["embedGpu"])


class CodeindexWindowTest(_EphemeralCase):

    def setUp(self):
        super().setUp()
        self.tmp = tempfile.mkdtemp(prefix="sm-ephemeral-idx-")
        self.root = os.path.join(self.tmp, "repo")
        os.makedirs(os.path.join(self.root, "src"))
        self.con = db.connect(os.path.join(self.tmp, "index.db"))
        write(os.path.join(self.root, "src", "a.py"),
              "def a():\n    return 1\n\n\ndef b():\n    return 2\n")

    def tearDown(self):
        self.con.close()
        shutil.rmtree(self.tmp, ignore_errors=True)
        super().tearDown()

    def _paths(self):
        return [os.path.join(self.root, "src", "a.py")]

    def test_threshold_gates_the_window(self):
        base = embed._depth()
        with mock.patch.object(config, "VRAM_WINDOW_MIN_TEXTS", 2):
            # below the threshold: no window, the CPU master serves it
            with codeindex._embed_window(1):
                self.assertEqual(base, embed._depth())
            # at the threshold: the window opens
            with codeindex._embed_window(2):
                self.assertEqual(base + 1, embed._depth())
        self.assertEqual(base, embed._depth())

    def test_index_paths_windows_a_run_over_the_threshold(self):
        state = self._use()
        with mock.patch.object(config, "VRAM_WINDOW_MIN_TEXTS", 2):
            files, symbols, changed = codeindex.index_paths(
                self.con, self.root, self._paths(), force=True)
        self.assertEqual(1, files)
        self.assertEqual(2, symbols)
        self.assertGreaterEqual(state["cuda_builds"], 1)  # the run rode the GPU
        # the window closed with the chunk loop: VRAM is back at rest
        self.assertIsNone(embed._gpu_model)
        self.assertEqual("idle", embed.gpu_status())
        # every symbol got its vector through the window's session
        vecs = self.con.execute("SELECT COUNT(*) FROM sym_vec").fetchone()[0]
        self.assertEqual(symbols, vecs)

    def test_index_paths_small_run_never_touches_vram(self):
        state = self._use()
        with mock.patch.object(config, "VRAM_WINDOW_MIN_TEXTS", 1000):
            codeindex.index_paths(self.con, self.root, self._paths(),
                                  force=True)
        self.assertEqual(0, state["cuda_builds"])  # CPU master only
        self.assertIsNone(embed._gpu_model)
        vecs = self.con.execute("SELECT COUNT(*) FROM sym_vec").fetchone()[0]
        self.assertEqual(2, vecs)


def write(full, text):
    os.makedirs(os.path.dirname(full), exist_ok=True)
    with open(full, "w", encoding="utf-8") as f:
        f.write(text)


if __name__ == "__main__":
    unittest.main()