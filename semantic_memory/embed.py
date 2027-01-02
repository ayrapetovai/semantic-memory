r"""Embeddings: fastembed + a multilingual model (Qwen3-Embedding-0.6B by
default), cached in config.MODEL_CACHE.

Vectors are stored as float32 BLOBs; cosine is computed with a numpy matrix when
numpy is available, otherwise in pure Python. Without fastembed these functions
return None and search works on text only.

Device selection (P10): SEMANTIC_MEMORY_EMBED_DEVICE (auto|cpu|cuda|ephemeral,
default auto). auto passes nothing to fastembed, whose own default
(cuda=Device.AUTO) picks CUDAExecutionProvider whenever onnxruntime was
built with it and falls back to CPU with a warning otherwise — a GPU-less
machine sees zero behaviour change. cpu forces CPUExecutionProvider;
cuda requires the provider (raises with the install command instead of
degrading silently). provider() reports which provider the model actually
uses — stats surfaces it so "did this index run on the GPU?" has an
answer. Vectors are device-independent up to fp rounding: the model stamp
does not change with the device and no index reset happens on a switch.

Which card: SEMANTIC_MEMORY_EMBED_CUDA_DEVICE pins the CUDA device index
(0-based, the order nvidia-smi lists devices in) of every CUDA session —
the cuda master, auto's detected one and the ephemeral window's — as the
CUDAExecutionProvider device_id option. Unset keeps fastembed's default
(device 0), so single-GPU machines are unaffected; a box whose GPU 0
belongs to something else (a game server, say) points this at the quiet
card. auto with the index set keeps its degrade-to-CPU shape — the index
is simply unused when the EP cannot load; the cpu/ephemeral at-rest
masters never touch CUDA, there the index only reaches the window.

Shared daemon (P17): SEMANTIC_MEMORY_EMBED_DEVICE=daemon routes every
embed() through embed_daemon's client instead of an in-process model: one
detached daemon process owns a single resident session (on the pinned
card) and all MCP servers of all sessions ride it — N servers no longer
mean N VRAM copies. The daemon is spawned lazily by the first client,
discovered through a state file in the cache, authenticated with a token,
kept alive by client leases and dropped the moment the last one goes —
EMBED_DAEMON_IDLE_MINUTES is the grace (>0 delays the exit, <0 = never).
Failures surface through the existing contract (embed() -> None) plus the
stats daemon status; there is no in-process fallback — daemon mode never
builds a RAM copy.

Ephemeral VRAM window (P15): ephemeral keeps the model in RAM at rest and
copies it into VRAM only while indexing runs. embed.vram_window() marks such
a window — codeindex.index_paths opens one around its chunk loop, and only
for runs of at least config.VRAM_WINDOW_MIN_TEXTS texts (below that the CPU
master beats the session build). embed() inside a window uses a lazily built
CUDA session; the outermost close drops it (del + gc.collect() returns
weights and arenas to the driver — measured back within ~0.5 s on an
RTX 5070 Ti, an idle CUDA context of ~200 MiB left until process exit).
Queries, facts and every embed outside a window run on the CPU master
(~50 ms per query). Depth is per-thread: a query served during a background
rebuild never rides the indexer's window. A window whose CUDA EP cannot load
degrades to the CPU master for the process lifetime; gpu_status() reports
idle|loaded|degraded (None outside ephemeral) and stats surfaces it.

Test support (P12): with SEMANTIC_MEMORY_EMBED_FAKE=1, embed() returns
deterministic fakevec hash vectors instead of loading the model — the unit
suite exercises every vector branch without a model load or subprocess
model reloads. available() keeps reporting the real install state.
"""

import array
import contextlib
import gc
import os
import threading

from . import config, fakevec

_model = None
# P15 ephemeral VRAM window state: the CUDA session exists only inside
# vram_window(); the depth is per-thread so a concurrent query never rides
# the indexer's window, and the degrade is sticky for the process.
_gpu_model = None
_window_depth = threading.local()
_gpu_degraded = False


def fake_enabled():
    """Whether the SEMANTIC_MEMORY_EMBED_FAKE test hook is on."""
    return os.environ.get("SEMANTIC_MEMORY_EMBED_FAKE") == "1"


def available():
    try:
        import fastembed  # noqa: F401
        return True
    except ImportError:
        return False


def _cuda_device_id():
    """The CUDA device index SEMANTIC_MEMORY_EMBED_CUDA_DEVICE pins; None unset.

    fastembed forwards the index to onnxruntime as the CUDAExecutionProvider
    device_id option — the same 0-based order nvidia-smi lists devices in.
    Unset keeps fastembed's default (device 0), so single-GPU machines are
    unaffected by the feature. Blank counts as unset; anything else must be
    a non-negative integer.
    """
    raw = os.environ.get("SEMANTIC_MEMORY_EMBED_CUDA_DEVICE")
    if raw is None or not raw.strip():
        return None
    try:
        idx = int(raw.strip())
    except ValueError:
        raise ValueError(
            "SEMANTIC_MEMORY_EMBED_CUDA_DEVICE must be an integer device "
            "index, 0-based (got %r)" % raw)
    if idx < 0:
        raise ValueError(
            "SEMANTIC_MEMORY_EMBED_CUDA_DEVICE must be >= 0 (got %r)" % raw)
    return idx


def _device_kwargs():
    """fastembed constructor kwargs for SEMANTIC_MEMORY_EMBED_DEVICE.

    cuda and providers are mutually exclusive in fastembed; auto passes
    neither (fastembed's Device.AUTO default decides). A pinned
    SEMANTIC_MEMORY_EMBED_CUDA_DEVICE rides along: auto keeps its Device.AUTO
    shape — the index is simply unused when the EP cannot load — and cuda
    pins it explicitly.
    """
    setting = os.environ.get("SEMANTIC_MEMORY_EMBED_DEVICE", "auto")
    setting = setting.strip().lower()
    if setting == "auto":
        dev = _cuda_device_id()
        return {"device_id": dev} if dev is not None else {}
    if setting in ("cpu", "ephemeral"):
        # ephemeral keeps the at-rest master on the CPU (RAM); its CUDA
        # session is built lazily inside vram_window() (_build_gpu_model).
        return {"providers": ["CPUExecutionProvider"]}
    if setting == "cuda":
        kwargs = {"cuda": True}
        dev = _cuda_device_id()
        if dev is not None:
            kwargs["device_id"] = dev
        return kwargs
    if setting == "daemon":
        raise ValueError(
            "SEMANTIC_MEMORY_EMBED_DEVICE=daemon has no in-process model — "
            "embed() routes through embed_daemon.client(); use auto/cpu/cuda "
            "to build one directly")
    raise ValueError(
        "SEMANTIC_MEMORY_EMBED_DEVICE must be auto, cpu, cuda, ephemeral "
        "or daemon (got %r)" % setting)


def mode():
    """The configured device mode, normalized; display-only, never raises."""
    return os.environ.get(
        "SEMANTIC_MEMORY_EMBED_DEVICE", "auto").strip().lower() or "auto"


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
    the stats surface works across fastembed versions. In daemon mode the
    label is the daemon's own provider suffixed " (daemon)", and None
    until this process's first hello (P17).
    """
    if mode() == "daemon":
        from . import embed_daemon  # lazy: embed_daemon imports this module
        c = embed_daemon.cached_client()
        return c.provider_label() if c is not None else None
    if _model is None:
        return None
    try:
        session = getattr(_model.model, "model", _model.model)
        providers = session.get_providers()
        return providers[0] if providers else None
    except Exception:
        return None


def _build_gpu_model():
    """The ephemeral CUDA session for an open window; None when degraded.

    Mirrors model()'s explicit-cuda provider check: fastembed falls back to
    CPU with a warning when the EP cannot load, and a window must not hold a
    CPU session under a GPU name (nor pay the ~2 GB master build for it).
    The degrade is sticky for the process; gpu_status() reports "degraded".
    """
    global _gpu_model, _gpu_degraded
    os.environ["FASTEMBED_CACHE_PATH"] = config.MODEL_CACHE
    from fastembed import TextEmbedding
    kwargs = {"cuda": True}
    dev = _cuda_device_id()
    if dev is not None:
        kwargs["device_id"] = dev
    try:
        m = TextEmbedding(model_name=config.MODEL_NAME, **kwargs)
        session = getattr(m.model, "model", m.model)
        providers = session.get_providers()
    except Exception:
        _gpu_degraded = True
        return None
    if not providers or providers[0] != "CUDAExecutionProvider":
        del m
        gc.collect()
        _gpu_degraded = True
        return None
    _gpu_model = m
    return m


@contextlib.contextmanager
def vram_window():
    """Mark the span during which indexing may hold the CUDA session (P15).

    Depth is counted per thread; the session is dropped when the outermost
    window closes — on every exit path, so an embedding that raises still
    releases what the window allocated. Indexing runs are single-threaded
    per process in practice; the counter is not a lock.
    """
    global _gpu_model
    _window_depth.depth = getattr(_window_depth, "depth", 0) + 1
    try:
        yield
    finally:
        _window_depth.depth = max(getattr(_window_depth, "depth", 1) - 1, 0)
        if _window_depth.depth == 0:
            m, _gpu_model = _gpu_model, None
            if m is not None:
                del m
                gc.collect()


def _depth():
    """This thread's open-window depth; 0 outside any window."""
    return getattr(_window_depth, "depth", 0)


def _active():
    """The model embed() uses now: the daemon client in daemon mode (P17),
    the window's CUDA session inside an open ephemeral window, otherwise
    the at-rest master."""
    if mode() == "daemon":
        from . import embed_daemon  # lazy: embed_daemon imports this module
        return embed_daemon.client()
    if _depth() > 0 and not _gpu_degraded and mode() == "ephemeral":
        if _gpu_model is None:
            _build_gpu_model()
        if _gpu_model is not None:
            return _gpu_model
    return model()


def daemon_status():
    """The shared daemon's state for stats surfaces (P17): None outside
    daemon mode; else a best-effort string ("not running",
    "pid 1234 · device 1 · alive", …). Never raises, never spawns; the
    liveness probe is a 0.5 s TCP connect, so stats never disturbs the
    daemon's lease bookkeeping."""
    if mode() != "daemon":
        return None
    try:
        from . import embed_daemon  # lazy: embed_daemon imports this module
        return embed_daemon.status_text()
    except Exception:
        return "status unavailable"


def gpu_status():
    """The ephemeral VRAM window state for stats surfaces: None outside
    ephemeral mode, else "idle" | "loaded" | "degraded"."""
    if mode() != "ephemeral":
        return None
    if _gpu_degraded:
        return "degraded"
    if _gpu_model is not None:
        return "loaded"
    return "idle"


def embed(texts, spawn=True):
    """Vectors for a list of texts; None when the library is unavailable.

    spawn=False (P18) tells the daemon client not to start a missing
    daemon: query-side calls pass it and degrade to the FTS-only path
    while the daemon is down; index-creation calls keep the default.
    """
    if not texts:
        return []
    if fake_enabled():
        # Test hook (P12): deterministic hash vectors, no model load.
        return fakevec.embed(texts)
    try:
        m = _active()
    except Exception:
        return None
    kw = {"allow_spawn": spawn} if mode() == "daemon" else {}
    out = []
    step = 32
    try:
        for i in range(0, len(texts), step):
            out.extend(m.embed(texts[i:i + step], batch_size=step, **kw))
    except Exception:
        # P17 owner contract: an embedding failure degrades to None (FTS
        # fallback; stats surface the daemon status), never raises through
        # a tool call (probed 2027-01-02: "daemon connection lost" leaked
        # to the MCP surface). The client closes dead connections itself,
        # so the next call reconnects or respawns.
        return None
    return [list(v) for v in out]


def pack(vec):
    return array.array("f", vec).tobytes()


def unpack(blob):
    return array.array("f", blob).tolist()
