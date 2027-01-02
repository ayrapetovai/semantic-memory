r"""P10: SEMANTIC_MEMORY_EMBED_DEVICE mapping and provider reporting.

fastembed is stubbed via sys.modules so no real runtime is touched: the
tests pin the kwargs each device setting passes, the explicit-cuda raise,
provider() reporting and the stats surface.
"""

import os
import sys
import types
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

from semantic_memory import db, embed, search  # noqa: E402


def _fake_fastembed(raise_on=None, provider=None):
    """A fastembed module stub whose TextEmbedding records its kwargs."""
    fake = types.ModuleType("fastembed")
    captured = {}

    class FakeTE:
        def __init__(self, **kwargs):
            # model_name is always passed; the tests pin the device kwargs
            captured.update({k: v for k, v in kwargs.items()
                             if k != "model_name"})
            if raise_on is not None:
                raise raise_on
            prov = provider or ("CUDAExecutionProvider"
                                if kwargs.get("cuda")
                                else "CPUExecutionProvider")
            self.model = types.SimpleNamespace(
                model=types.SimpleNamespace(
                    get_providers=lambda: [prov]))

    fake.TextEmbedding = FakeTE
    return fake, captured


class EmbedDeviceTest(unittest.TestCase):
    def setUp(self):
        self._saved_model = embed._model
        self._saved_device = os.environ.get("SEMANTIC_MEMORY_EMBED_DEVICE")
        self._saved_cuda_device = os.environ.get("SEMANTIC_MEMORY_EMBED_CUDA_DEVICE")
        self._saved_fastembed = sys.modules.get("fastembed")
        embed._model = None
        # hermetic: the pinned-index tests set it explicitly; an ambient
        # value (a real deployment may export one) must not leak in
        os.environ.pop("SEMANTIC_MEMORY_EMBED_CUDA_DEVICE", None)

    def tearDown(self):
        embed._model = self._saved_model
        if self._saved_device is None:
            os.environ.pop("SEMANTIC_MEMORY_EMBED_DEVICE", None)
        else:
            os.environ["SEMANTIC_MEMORY_EMBED_DEVICE"] = self._saved_device
        if self._saved_cuda_device is None:
            os.environ.pop("SEMANTIC_MEMORY_EMBED_CUDA_DEVICE", None)
        else:
            os.environ["SEMANTIC_MEMORY_EMBED_CUDA_DEVICE"] = self._saved_cuda_device
        if self._saved_fastembed is None:
            sys.modules.pop("fastembed", None)
        else:
            sys.modules["fastembed"] = self._saved_fastembed

    def _use(self, setting, raise_on=None, provider=None):
        fake, captured = _fake_fastembed(raise_on=raise_on,
                                         provider=provider)
        sys.modules["fastembed"] = fake
        if setting is None:
            os.environ.pop("SEMANTIC_MEMORY_EMBED_DEVICE", None)
        else:
            os.environ["SEMANTIC_MEMORY_EMBED_DEVICE"] = setting
        return captured

    def test_auto_passes_nothing(self):
        captured = self._use("auto")
        embed.model()
        self.assertEqual({}, captured)
        captured = self._use(None)  # unset == auto
        embed._model = None
        embed.model()
        self.assertEqual({}, captured)

    def test_cpu_passes_providers_only(self):
        captured = self._use("cpu")
        embed.model()
        self.assertEqual({"providers": ["CPUExecutionProvider"]}, captured)

    def test_cuda_passes_cuda_true_only(self):
        captured = self._use("cuda")
        embed.model()
        self.assertEqual({"cuda": True}, captured)

    def test_cuda_device_pins_the_index(self):
        os.environ["SEMANTIC_MEMORY_EMBED_CUDA_DEVICE"] = "1"
        captured = self._use("cuda")
        embed.model()
        self.assertEqual({"cuda": True, "device_id": 1}, captured)

    def test_auto_device_passes_only_the_index(self):
        # auto keeps its Device.AUTO shape; the pinned index rides along as
        # the only kwarg (fastembed ignores it when the EP cannot load)
        os.environ["SEMANTIC_MEMORY_EMBED_CUDA_DEVICE"] = " 1 "
        captured = self._use("auto")
        embed.model()
        self.assertEqual({"device_id": 1}, captured)

    def test_cpu_masters_ignore_the_pinned_device(self):
        os.environ["SEMANTIC_MEMORY_EMBED_CUDA_DEVICE"] = "1"
        captured = self._use("cpu")
        embed.model()
        self.assertEqual({"providers": ["CPUExecutionProvider"]}, captured)

    def test_bad_pinned_device_raises(self):
        for bad in ("one", "-1", "1.5"):
            os.environ["SEMANTIC_MEMORY_EMBED_CUDA_DEVICE"] = bad
            self._use("auto")
            embed._model = None
            with self.assertRaises(ValueError):
                embed.model()

    def test_blank_pinned_device_counts_as_unset(self):
        os.environ["SEMANTIC_MEMORY_EMBED_CUDA_DEVICE"] = "  "
        captured = self._use("auto")
        embed.model()
        self.assertEqual({}, captured)

    def test_cuda_unavailable_raises_with_install_hint(self):
        self._use("cuda", raise_on=ValueError(
            "Provider CUDAExecutionProvider is not available."))
        with self.assertRaises(RuntimeError) as ctx:
            embed.model()
        msg = str(ctx.exception)
        self.assertIn("SEMANTIC_MEMORY_EMBED_DEVICE=cuda", msg)
        self.assertIn("onnxruntime-gpu", msg)

    def test_cuda_silent_fallback_to_cpu_raises(self):
        # fastembed catches the EP failure internally and constructs the
        # model on CPU with a warning — construction succeeds, so the
        # provider check after model() is what keeps cuda explicit.
        self._use("cuda", provider="CPUExecutionProvider")
        with self.assertRaises(RuntimeError) as ctx:
            embed.model()
        self.assertIn("fell back to CPUExecutionProvider",
                      str(ctx.exception))
        self.assertIsNone(embed._model)  # nothing half-built left behind

    def test_unknown_setting_raises(self):
        self._use("tpu")
        with self.assertRaises(ValueError):
            embed.model()

    def test_provider_none_before_use(self):
        self.assertIsNone(embed.provider())

    def test_provider_after_use(self):
        self._use("cuda")
        embed.model()
        self.assertEqual("CUDAExecutionProvider", embed.provider())
        self._use("cpu")
        embed._model = None
        embed.model()
        self.assertEqual("CPUExecutionProvider", embed.provider())

    def test_provider_swallows_broken_session(self):
        self._use("auto")
        embed._model = types.SimpleNamespace(model=object())
        self.assertIsNone(embed.provider())


class StatsProviderTest(unittest.TestCase):
    def setUp(self):
        import tempfile
        self.tmp = tempfile.mkdtemp(prefix="sm-device-")
        self.con = db.connect(os.path.join(self.tmp, "index.db"))
        self._saved = embed.provider
        self._saved_device = os.environ.get("SEMANTIC_MEMORY_EMBED_DEVICE")
        os.environ["SEMANTIC_MEMORY_EMBED_DEVICE"] = "auto"

    def tearDown(self):
        embed.provider = self._saved
        if self._saved_device is None:
            os.environ.pop("SEMANTIC_MEMORY_EMBED_DEVICE", None)
        else:
            os.environ["SEMANTIC_MEMORY_EMBED_DEVICE"] = self._saved_device
        self.con.close()

    def test_stats_reports_embed_provider(self):
        embed.provider = lambda: "CUDAExecutionProvider"
        st = search.stats(self.con, freshness=False)
        self.assertEqual("CUDAExecutionProvider", st["embedProvider"])
        embed.provider = lambda: None
        st = search.stats(self.con, freshness=False)
        self.assertIsNone(st["embedProvider"])


if __name__ == "__main__":
    unittest.main()