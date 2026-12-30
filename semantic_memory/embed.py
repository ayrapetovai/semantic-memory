r"""Embeddings: fastembed + a multilingual model (Qwen3-Embedding-0.6B by
default), cached in config.MODEL_CACHE.

Vectors are stored as float32 BLOBs; cosine is computed with a numpy matrix when
numpy is available, otherwise in pure Python. Without fastembed these functions
return None and search works on text only.

Device selection (P10): SEMANTIC_MEMORY_EMBED_DEVICE (auto|cpu|cuda,
default auto). auto passes nothing to fastembed, whose own default
(cuda=Device.AUTO) picks CUDAExecutionProvider whenever onnxruntime was
built with it and falls back to CPU with a warning otherwise — a GPU-less
machine sees zero behaviour change. cpu forces CPUExecutionProvider;
cuda requires the provider (raises with the install command instead of
degrading silently). provider() reports which provider the model actually
uses — stats surfaces it so "did this index run on the GPU?" has an
answer. Vectors are device-independent up to fp rounding: the model stamp
does not change with the device and no index reset happens on a switch.

Test support (P12): with SEMANTIC_MEMORY_EMBED_FAKE=1, embed() returns
deterministic fakevec hash vectors instead of loading the model — the unit
suite exercises every vector branch without a model load or subprocess
model reloads. available() keeps reporting the real install state.
"""

import array
import os

from . import config, fakevec

_model = None


def fake_enabled():
    """Whether the SEMANTIC_MEMORY_EMBED_FAKE test hook is on."""
    return os.environ.get("SEMANTIC_MEMORY_EMBED_FAKE") == "1"


def available():
    try:
        import fastembed  # noqa: F401
        return True
    except ImportError:
        return False


def _device_kwargs():
    """fastembed constructor kwargs for SEMANTIC_MEMORY_EMBED_DEVICE.

    cuda and providers are mutually exclusive in fastembed; auto passes
    neither (fastembed's Device.AUTO default decides).
    """
    setting = os.environ.get("SEMANTIC_MEMORY_EMBED_DEVICE", "auto")
    setting = setting.strip().lower()
    if setting == "auto":
        return {}
    if setting == "cpu":
        return {"providers": ["CPUExecutionProvider"]}
    if setting == "cuda":
        return {"cuda": True}
    raise ValueError(
        "SEMANTIC_MEMORY_EMBED_DEVICE must be auto, cpu or cuda (got %r)"
        % setting)


_CUDA_HINT = (
    "SEMANTIC_MEMORY_EMBED_DEVICE=cuda but the CUDA execution provider is "
    "unavailable (%s). Install the GPU runtime: pip uninstall -y onnxruntime "
    '&& pip install "onnxruntime-gpu[cuda,cudnn]" (NVIDIA driver 580+)')


def model():
    global _model
    if _model is None:
        os.environ["FASTEMBED_CACHE_PATH"] = config.MODEL_CACHE
        from fastembed import TextEmbedding
        kwargs = _device_kwargs()
        want_cuda = bool(kwargs.get("cuda"))
        try:
            _model = TextEmbedding(model_name=config.MODEL_NAME, **kwargs)
        except Exception as exc:
            if want_cuda:
                raise RuntimeError(_CUDA_HINT % exc) from exc
            raise
        if want_cuda:
            # fastembed catches the EP failure internally and falls back to
            # CPU with a warning — construction succeeds anyway. An explicit
            # cuda request must not degrade silently: verify the provider.
            got = provider()
            if got != "CUDAExecutionProvider":
                _model = None
                raise RuntimeError(_CUDA_HINT % ("model fell back to %s" % got))
    return _model


def provider():
    """The execution provider the model actually uses; None before first use.

    Never loads the model. fastembed wraps the ORT session one level deep
    (TextEmbedding.model -> OnnxModel.model); both shapes are handled so
    the stats surface works across fastembed versions.
    """
    if _model is None:
        return None
    try:
        session = getattr(_model.model, "model", _model.model)
        providers = session.get_providers()
        return providers[0] if providers else None
    except Exception:
        return None


def embed(texts):
    """Vectors for a list of texts; None when the library is unavailable."""
    if not texts:
        return []
    if fake_enabled():
        # Test hook (P12): deterministic hash vectors, no model load.
        return fakevec.embed(texts)
    try:
        m = model()
    except Exception:
        return None
    out = []
    step = 32
    for i in range(0, len(texts), step):
        out.extend(m.embed(texts[i:i + step], batch_size=step))
    return [list(v) for v in out]


def pack(vec):
    return array.array("f", vec).tobytes()


def unpack(blob):
    return array.array("f", blob).tolist()
