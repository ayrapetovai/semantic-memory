r"""Embeddings: fastembed + a multilingual model (Qwen3-Embedding-0.6B by
default), cached in config.MODEL_CACHE.

Vectors are stored as float32 BLOBs; cosine is computed with a numpy matrix when
numpy is available, otherwise in pure Python. Without fastembed these functions
return None and search works on text only.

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


def model():
    global _model
    if _model is None:
        os.environ["FASTEMBED_CACHE_PATH"] = config.MODEL_CACHE
        from fastembed import TextEmbedding
        _model = TextEmbedding(model_name=config.MODEL_NAME)
    return _model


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
