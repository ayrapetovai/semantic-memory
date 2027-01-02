r"""Shared embedding daemon (P17): one process owns the model, every MCP
server rides it.

Why: each MCP server is its own OS process and an onnxruntime session has
no cross-process sharing — N active sessions each built their own copy
(~3.2 GiB of VRAM for Qwen3-0.6B each). SEMANTIC_MEMORY_EMBED_DEVICE=daemon
routes every embed() through this module's client instead: one daemon
process holds a single resident CUDA session on the pinned card
(SEMANTIC_MEMORY_EMBED_CUDA_DEVICE) and serves all of them.

The lifecycle is self-managed — the harness has no supervisor for this, and
its MCP servers are restarted per directory and on config reload, so a
daemon tied to them would die mid-use:

- The first client that needs a daemon spawns it: a detached subprocess
  (detached so the spawning server's death cannot kill it while other
  servers still lease it), serialized by a lock file so concurrent
  first-users spawn exactly one. The state file (port, pid, token)
  appears only once the daemon can serve; the token authenticates
  clients (local trust boundary: the file lives in the user's cache dir).
- Each client holds one persistent connection; that is a lease. At zero
  leases the daemon exits at once by default — the MCP-like lifecycle
  the owner chose on 2027-01-02: it dies with the last user and is
  respawned on the next embed. config.EMBED_DAEMON_IDLE_MINUTES is the
  grace: >0 delays the exit by that many minutes, <0 = never. Exiting
  returns the VRAM to the card.
- P18, two VRAM-hygiene rules the owner chose on 2027-01-02. Traffic
  idle: the daemon exits EMBED_DAEMON_IDLE_SECONDS (default 20) after
  the last embedded request even with live leases — the card comes back
  between work bursts (the owner's Comfy workflow). Spawn policy: only
  index-creation calls may spawn a missing daemon; query-side calls
  (search) pass allow_spawn=False and degrade to the FTS-only path while
  the daemon is down.
- A dead daemon is respawned on the next allowed embed. Spawn failure
  surfaces through the existing embed() contract (None) plus the stats
  daemon status — there is no in-process fallback: daemon mode never
  builds a RAM copy.

Protocol (NDJSON over 127.0.0.1 TCP, one JSON object per line):

    -> {"op": "hello", "token": ..., "pid": ...}
    <- {"ok": true, "model": ..., "dim": ..., "provider": ...,
        "device": ..., "pid": ..., "leases": ..., "idle_minutes": ...}
    -> {"op": "embed", "id": ..., "texts": [...]}
    <- {"ok": true, "id": ..., "fmt": "f32le-b64", "data": "<base64>"}
    -> {"op": "ping", "token": ...}     (no lease)
    -> {"op": "stop", "token": ...}     (shutdown)

Test support (P12 lineage): the daemon honours SEMANTIC_MEMORY_EMBED_FAKE=1
(fakevec vectors, no fastembed import), and DaemonServer/DaemonClient take
an explicit state dir and model, so the unit suite runs the real socket
protocol without a model.
"""

import array
import base64
import hashlib
import json
import os
import secrets
import socket
import subprocess
import sys
import threading
import time

from . import config, embed, fakevec

# --------------------------------------------------------------------------
# paths: one daemon per model + pinned device, discovered through the cache
# --------------------------------------------------------------------------


def daemon_dir():
    """State/log dir: SEMANTIC_MEMORY_EMBED_DAEMON_DIR (the live env wins
    over the import-time config snapshot, so a launcher or a test can
    repoint the daemon after import) or the XDG cache."""
    explicit = (os.environ.get("SEMANTIC_MEMORY_EMBED_DAEMON_DIR")
                or config.EMBED_DAEMON_DIR)
    if explicit:
        return os.path.abspath(os.path.expanduser(explicit))
    cache = (os.environ.get("XDG_CACHE_HOME")
             or os.path.join(os.path.expanduser("~"), ".cache"))
    return os.path.join(cache, "semantic-memory", "embed-daemon")


def daemon_key():
    """File stem for one daemon: model name + pinned device index.

    A different SEMANTIC_MEMORY_EMBED_CUDA_DEVICE is a different daemon
    (a different card), so the key includes the index; unset device is
    its own key (fastembed's default card).
    """
    dev = embed._cuda_device_id()
    return hashlib.sha256(
        ("%s|%s" % (config.MODEL_NAME, dev)).encode("utf-8")).hexdigest()[:12]


def state_path(state_dir=None):
    return os.path.join(state_dir or daemon_dir(), daemon_key() + ".json")


def lock_path(state_dir=None):
    return os.path.join(state_dir or daemon_dir(), daemon_key() + ".lock")


def log_path(state_dir=None):
    return os.path.join(state_dir or daemon_dir(), daemon_key() + ".log")


def stderr_log_path(state_dir=None):
    """The child's raw stderr: ORT warnings, tracebacks, [daemon] lines."""
    return os.path.join(state_dir or daemon_dir(),
                        daemon_key() + ".stderr.log")


def _read_state(state_dir=None):
    """The state file as a dict, or None (missing, corrupt or shapeless)."""
    try:
        with open(state_path(state_dir), "r", encoding="utf-8") as f:
            st = json.load(f)
    except (OSError, ValueError):
        return None
    if not isinstance(st, dict) or "port" not in st:
        return None
    return st


def _retry_briefly(op):
    """Run op() until it succeeds, a FileNotFoundError ends it, or a brief
    window passes.

    Windows blocks unlink/replace on files with open handles — Python opens
    without FILE_SHARE_DELETE — and _read_state()/status() readers can hold
    one for microseconds. A swallowed one-shot failure would leave a state
    file outliving the daemon it describes (the 2027-01-02 full-suite runs
    caught the handler's unlink blocked by the test's own poll read, twice).
    """
    end = time.monotonic() + 2.0
    while True:
        try:
            op()
            return True
        except FileNotFoundError:
            return True  # already gone: the goal state
        except OSError:
            if time.monotonic() >= end:
                return False
            time.sleep(0.025)


def _write_state(st, state_dir=None):
    """Atomic state-file write (tmp + os.replace); readers never see a
    half-written file. The replace retries briefly: on Windows an open
    reader handle blocks it (see _retry_briefly)."""
    path = state_path(state_dir)
    os.makedirs(state_dir or daemon_dir(), exist_ok=True)
    tmp = "%s.tmp%d" % (path, os.getpid())
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(st, f)
    if not _retry_briefly(lambda: os.replace(tmp, path)):
        raise OSError("could not publish the state file %s" % path)


def _unlink_state(state_dir=None):
    """Delete the state file; best effort, but a brief Windows handle
    collision (a concurrent reader) is retried rather than swallowed —
    a survivor file outlives the daemon it describes."""
    _retry_briefly(lambda: os.unlink(state_path(state_dir)))


def _log(state_dir, msg):
    """One timestamped line in the daemon log; best effort, never raises."""
    try:
        d = state_dir or daemon_dir()
        os.makedirs(d, exist_ok=True)
        line = "[%s] %s\n" % (time.strftime("%Y-%m-%d %H:%M:%S"), msg)
        with open(log_path(d), "a", encoding="utf-8") as f:
            f.write(line)
    except OSError:
        pass


# --------------------------------------------------------------------------
# client
# --------------------------------------------------------------------------


class DaemonError(RuntimeError):
    """The daemon is unreachable, refused us, or failed a request."""


class DaemonClient:
    """Thread-safe client for one daemon (its state dir).

    ensure() connects to a live daemon or spawns one (lock-serialized,
    single-flight); embed()/ping() ride the persistent connection — the
    connection is the lease that keeps the daemon alive. A connection
    error resets the client; the next call reconnects, and respawns when
    the daemon is gone.
    """

    def __init__(self, state_dir=None, spawn_timeout=None):
        self._dir = state_dir or daemon_dir()
        self._timeout = (config.EMBED_DAEMON_SPAWN_TIMEOUT
                         if spawn_timeout is None else spawn_timeout)
        self._lock = threading.RLock()
        self._sock = None
        self._file = None
        self._info = None       # the hello response: model, dim, provider, ...
        self._last_error = None
        self._blocked_until = 0.0
        self._rpc_id = 0

    # -- connection management --

    def ensure(self, allow_spawn=True):
        """A live connection: reuse it, reconnect from state, or spawn.

        allow_spawn=False is the P18 spawn policy: query-side calls may
        connect to a running daemon but never start a missing one.
        """
        with self._lock:
            if self._file is not None:
                return self
            st = _read_state(self._dir)
            if st is not None:
                try:
                    self._connect(st)
                    return self
                except (OSError, DaemonError) as exc:
                    self._last_error = str(exc)
            if not allow_spawn:
                raise DaemonError(
                    "embed daemon is not running; this call may not spawn "
                    "it (only index operations do)")
            self._spawn_and_wait()
            return self

    def _connect(self, st):
        host = st.get("host") or "127.0.0.1"
        sock = socket.create_connection((host, int(st["port"])), timeout=5)
        sock.settimeout(60)
        f = sock.makefile("rwb")
        try:
            hello = self._rpc(f, {"op": "hello", "token": st.get("token"),
                                  "pid": os.getpid()})
        except Exception:
            sock.close()
            raise
        if not hello.get("ok"):
            sock.close()
            raise DaemonError("daemon refused the connection: %s"
                              % hello.get("error"))
        if hello.get("model") != config.MODEL_NAME:
            # A running daemon serving another model is not replaceable from
            # here; the spawn path leaves it to idle-exit on its own.
            sock.close()
            raise DaemonError(
                "daemon serves model %r, this process wants %r — stale state "
                "file or diverging environments"
                % (hello.get("model"), config.MODEL_NAME))
        if not isinstance(hello.get("dim"), int) or hello["dim"] <= 0:
            sock.close()
            raise DaemonError("daemon reported a bad dim: %r"
                              % hello.get("dim"))
        self._sock, self._file, self._info = sock, f, hello
        self._last_error = None

    def _close(self):
        for obj in (self._file, self._sock):
            try:
                if obj is not None:
                    obj.close()
            except OSError:
                pass
        self._file = None
        self._sock = None
        self._info = None

    @staticmethod
    def _rpc(f, obj):
        f.write((json.dumps(obj) + "\n").encode("utf-8"))
        f.flush()
        line = f.readline()
        if not line:
            raise OSError("daemon closed the connection")
        return json.loads(line.decode("utf-8"))

    def _spawn_and_wait(self):
        """Spawn the daemon under the lock and wait until it can serve.

        The lock is held from the state re-check until the daemon answers
        a hello, so concurrent first-users produce exactly one daemon: the
        second finds a live state under the lock and connects instead.
        """
        now = time.monotonic()
        if now < self._blocked_until:
            raise DaemonError(self._last_error or
                              "embed daemon spawn is cooling down after a "
                              "recent failure")
        deadline = now + self._timeout
        lock = lock_path(self._dir)
        acquired = False
        while True:
            try:
                os.makedirs(self._dir, exist_ok=True)
                fd = os.open(lock, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
                os.write(fd, str(os.getpid()).encode("ascii"))
                os.close(fd)
                acquired = True
                break
            except FileExistsError:
                if time.monotonic() > deadline:
                    raise DaemonError(
                        "another client is spawning the embed daemon and the "
                        "lock outlasted the spawn timeout")
                time.sleep(0.1)
        try:
            st = _read_state(self._dir)
            if st is not None:
                try:
                    self._connect(st)  # the lock holder finished while we waited
                    return
                except (OSError, DaemonError):
                    pass  # stale state under the lock: replace the daemon
            _spawn_process(self._dir)
            while time.monotonic() < deadline:
                st = _read_state(self._dir)
                if st is not None:
                    try:
                        self._connect(st)
                        return
                    except (OSError, DaemonError):
                        pass
                time.sleep(0.2)
            raise DaemonError(
                "embed daemon did not become ready within %ss — see %s "
                "(startup tracebacks) or %s (daemon log)"
                % (self._timeout, stderr_log_path(self._dir),
                   log_path(self._dir)))
        except DaemonError as exc:
            self._last_error = str(exc)
            self._blocked_until = time.monotonic() + 5.0
            raise
        finally:
            if acquired:
                try:
                    os.unlink(lock)
                except OSError:
                    pass

    # -- RPC --

    def embed(self, texts, batch_size=None, allow_spawn=True):
        """Vectors for texts. batch_size is accepted for interface parity
        with fastembed models and ignored — the daemon batches internally.
        allow_spawn=False (P18): connect to a running daemon only, never
        start a missing one; the call then raises DaemonError and the
        embed() contract degrades it to None."""
        texts = list(texts)
        with self._lock:
            resp = None
            for attempt in (0, 1):
                self.ensure(allow_spawn=allow_spawn)
                self._rpc_id += 1
                try:
                    resp = self._rpc(self._file,
                                     {"op": "embed", "id": self._rpc_id,
                                      "texts": texts})
                    break
                except OSError as exc:
                    self._close()
                    if attempt:
                        raise DaemonError("daemon connection lost: %s" % exc)
                    # One retry: the daemon may have died under this open
                    # connection (stop, crash) — the fresh ensure() reconnects
                    # from state or respawns, so a death costs one respawn
                    # wait instead of degrading an embed() to None first
                    # (probed 2027-01-02: the stale connection surfaced as
                    # an MCP tool error)
            if not resp.get("ok"):
                raise DaemonError("daemon embed failed: %s" % resp.get("error"))
            if resp.get("fmt") != "f32le-b64":
                raise DaemonError("daemon returned fmt %r" % resp.get("fmt"))
            dim = int(self._info["dim"])
            flat = array.array("f")
            flat.frombytes(base64.b64decode(resp.get("data", "")))
            if len(flat) != len(texts) * dim:
                raise DaemonError(
                    "daemon returned %d floats for %d texts of dim %d"
                    % (len(flat), len(texts), dim))
            return [flat[i * dim:(i + 1) * dim].tolist()
                    for i in range(len(texts))]

    def ping(self):
        """The daemon's info over the current connection (leased or not)."""
        with self._lock:
            self.ensure()
            return self._rpc(self._file, {"op": "ping"})

    def stop(self):
        """Ask the daemon to shut down; False when nothing answered."""
        st = _read_state(self._dir)
        if st is None:
            return False
        try:
            sock = socket.create_connection(
                (st.get("host") or "127.0.0.1", int(st["port"])), timeout=5)
            f = sock.makefile("rwb")
            resp = DaemonClient._rpc(
                f, {"op": "stop", "token": st.get("token")})
            sock.close()
            return bool(resp.get("ok"))
        except OSError:
            return False

    def status(self):
        """Best-effort read-only status string; never spawns, never raises.

        Liveness is a 0.5 s TCP probe against the state file — no RPC, so
        stats never disturbs the daemon's lease bookkeeping.
        """
        st = _read_state(self._dir)
        if st is None:
            return "not running"
        parts = ["pid %s" % st.get("pid"),
                 "device %s" % (st.get("device")
                                if st.get("device") is not None else "-")]
        try:
            s = socket.create_connection(
                (st.get("host") or "127.0.0.1", int(st["port"])), timeout=0.5)
            s.close()
            parts.append("alive")
        except OSError:
            parts.append("stale")
        if self._last_error:
            parts.append("last error: %s" % self._last_error)
        return " · ".join(parts)

    def provider_label(self):
        """The provider string for stats: None until the first hello."""
        if self._info is None:
            return None
        return "%s (daemon)" % self._info.get("provider")

    def close(self):
        """Drop the connection (releases the daemon's lease for us)."""
        with self._lock:
            self._close()


_client = None
_client_lock = threading.Lock()


def client():
    """The process-wide DaemonClient, created on first use."""
    global _client
    with _client_lock:
        if _client is None:
            _client = DaemonClient()
        return _client


def cached_client():
    """The process client when it exists; None otherwise (never creates)."""
    return _client


def status_text(state_dir=None):
    """status() of the process client when there is one, else a fresh one."""
    c = _client if _client is not None else DaemonClient(state_dir)
    return c.status()


def _daemon_python():
    """The interpreter to respawn the daemon with — windowless on Windows.

    Inside a venv the venv's own python is preferred: the base interpreter
    only regains the venv environment when the venv launcher starts it.
    On Windows pythonw.exe is preferred over python.exe: the launcher hop
    does not forward CREATE_NO_WINDOW to the base interpreter, and a
    console-subsystem daemon flashes a console window on every spawn (the
    GUI subsystem never allocates one — probed: console=True via python.exe,
    False via pythonw.exe under identical flags).
    """
    if os.name == "nt":
        dirs = []
        if sys.prefix != getattr(sys, "base_prefix", sys.prefix):
            dirs.append(os.path.join(sys.prefix, "Scripts"))
        dirs.append(os.path.dirname(sys.executable))
        for d in dirs:
            cand = os.path.join(d, "pythonw.exe")
            if os.path.exists(cand):
                return cand
    if sys.prefix != getattr(sys, "base_prefix", sys.prefix):
        sub = "Scripts" if os.name == "nt" else "bin"
        name = "python.exe" if os.name == "nt" else "python3"
        cand = os.path.join(sys.prefix, sub, name)
        if os.path.exists(cand):
            return cand
    return sys.executable


def _spawn_process(state_dir):
    """Start the daemon detached.

    Structured _log lines and the child's raw stderr go to separate
    files: the inherited stderr handle and _log()'s per-call appends
    have independent file positions, and sharing one file makes them
    overwrite each other (probed 2027-01-02: "[daemon] stopped"
    clobbered the middle of the "daemon up" line, garbling the log).
    """
    os.makedirs(state_dir, exist_ok=True)
    env = dict(os.environ)
    pp = env.get("PYTHONPATH")
    env["PYTHONPATH"] = config.ROOT + (os.pathsep + pp if pp else "")
    logf = open(log_path(state_dir), "ab", buffering=0)
    errf = open(stderr_log_path(state_dir), "ab", buffering=0)
    try:
        kw = {}
        if os.name == "nt":
            kw["creationflags"] = (getattr(subprocess, "DETACHED_PROCESS", 0)
                                   | getattr(subprocess,
                                           "CREATE_NEW_PROCESS_GROUP", 0)
                                   | getattr(subprocess, "CREATE_NO_WINDOW", 0))
        else:
            kw["start_new_session"] = True
        subprocess.Popen(
            [_daemon_python(), "-m", "semantic_memory.embed_daemon", "--serve"],
            cwd=config.ROOT, env=env, stdin=subprocess.DEVNULL,
            stdout=logf, stderr=errf, **kw)
    finally:
        logf.close()
        errf.close()


# --------------------------------------------------------------------------
# server
# --------------------------------------------------------------------------


class _FakeModel:
    """The P12 fake hook on the daemon side: fakevec vectors, no fastembed."""

    def embed(self, texts, batch_size=32):
        return fakevec.embed(list(texts))


def build_model():
    """The resident model and its provider label.

    Real path: embed.model() with the device forced to cuda — the daemon IS
    the cuda master, the card comes from SEMANTIC_MEMORY_EMBED_CUDA_DEVICE,
    and embed.model()'s provider check keeps a silent CPU fallback from
    posing as GPU (it raises with the install hint instead).
    """
    if embed.fake_enabled():
        return _FakeModel(), "FAKEExecutionProvider"
    os.environ["SEMANTIC_MEMORY_EMBED_DEVICE"] = "cuda"
    m = embed.model()
    return m, embed.provider()


class DaemonServer:
    """The daemon's serving side; in-process (tests) or through serve()."""

    def __init__(self, model=None, provider=None, state_dir=None,
                 idle_minutes=None, idle_seconds=None, token=None,
                 model_name=None):
        self._dir = state_dir or daemon_dir()
        self._model = model
        self._provider = provider
        self._idle = (config.EMBED_DAEMON_IDLE_MINUTES
                      if idle_minutes is None else idle_minutes)
        self._idle_secs = (config.EMBED_DAEMON_IDLE_SECONDS
                           if idle_seconds is None else idle_seconds)
        self._last_embed = time.monotonic()
        self._token = token or secrets.token_hex(16)
        self._model_name = model_name or config.MODEL_NAME
        self._state_lock = threading.Lock()
        self._model_lock = threading.Lock()
        self._leases = 0
        self._listener = None
        self._stopping = threading.Event()
        self._idle_cancel = threading.Event()
        self.info = None

    # -- lifecycle --

    def start(self):
        """Build the model, bind, publish state, accept. Returns the info."""
        if self._model is None:
            self._model, self._provider = build_model()
        # fastembed's embed() is a generator — take the first vector without
        # subscripting it (the stub and fake models return lists; both work)
        probe = next(iter(self._model.embed(["dimension probe"],
                                            batch_size=1)))
        dim = len(probe)
        device = embed._cuda_device_id()
        sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        sock.bind(("127.0.0.1", 0))
        sock.listen(16)
        self._listener = sock
        self.info = {"pid": os.getpid(), "host": "127.0.0.1",
                     "port": sock.getsockname()[1], "token": self._token,
                     "model": self._model_name, "dim": dim,
                     "provider": self._provider, "device": device}
        _write_state(self.info, self._dir)
        self._last_embed = time.monotonic()
        _log(self._dir,
             "daemon up: pid %d port %d model %s provider %s device %s "
             "dim %d idle %s min traffic %s s"
             % (self.info["pid"], self.info["port"], self._model_name,
                self._provider, device, dim, self._idle, self._idle_secs))
        threading.Thread(target=self._accept_loop, daemon=True).start()
        if self._idle_secs >= 0:
            threading.Thread(target=self._traffic_watch, daemon=True).start()
        return self.info

    def stop(self):
        if self._stopping.is_set():
            return
        self._idle_cancel.set()
        sock = self._listener
        self._listener = None
        if sock is not None:
            try:
                sock.close()  # the accept loop wakes with an error and exits
            except OSError:
                pass
        _unlink_state(self._dir)
        _log(self._dir, "daemon down: pid %d" % os.getpid())
        # _stopping LAST: wait() in the main thread wakes here, and the
        # process must not die before this thread finished its teardown —
        # with set() first, the exit raced the handler for the "daemon
        # down" line and the state unlink (probed 2027-01-02: the line
        # went missing twice, the ack was lost once)
        self._stopping.set()

    def wait(self):
        self._stopping.wait()

    # -- serving --

    def _accept_loop(self):
        while not self._stopping.is_set():
            sock = self._listener
            if sock is None:
                break
            try:
                conn, _addr = sock.accept()
            except OSError:
                break  # closed by stop()
            threading.Thread(target=self._handle, args=(conn,),
                             daemon=True).start()

    def _info_resp(self, leases):
        resp = dict(self.info)
        resp.pop("token", None)
        resp["leases"] = leases
        resp["idle_minutes"] = self._idle
        resp["idle_seconds"] = self._idle_secs
        return resp

    def _handle(self, conn):
        f = conn.makefile("rwb")
        leased = False
        try:
            while True:
                line = f.readline()
                if not line:
                    break
                try:
                    req = json.loads(line.decode("utf-8"))
                except ValueError:
                    self._send(f, {"ok": False, "error": "bad json"})
                    continue
                op = req.get("op")
                if op == "hello":
                    if req.get("token") != self._token:
                        self._send(f, {"ok": False, "error": "bad token"})
                        break
                    with self._state_lock:
                        self._leases += 1
                        n = self._leases
                    self._idle_cancel.set()  # a lease cancels idle-exit
                    leased = True
                    resp = self._info_resp(n)
                    self._send(f, dict(resp, ok=True))
                    _log(self._dir, "lease acquired: %d" % n)
                elif op == "embed":
                    if not leased:
                        self._send(f, {"ok": False, "id": req.get("id"),
                                       "error": "hello first"})
                        continue
                    self._serve_embed(f, req)
                elif op == "ping":
                    if not leased and req.get("token") != self._token:
                        self._send(f, {"ok": False, "error": "bad token"})
                        break
                    with self._state_lock:
                        n = self._leases
                    self._send(f, dict(self._info_resp(n), ok=True))
                elif op == "stop":
                    if req.get("token") != self._token:
                        self._send(f, {"ok": False, "error": "bad token"})
                        break
                    # Ack first, then stop: stop() sets the shutdown event
                    # and wakes the main thread, which races this handler —
                    # a process exit first leaves the caller reading EOF
                    # and reporting "stop failed" although the shutdown
                    # succeeded (probed 2027-01-02 under load; the tests
                    # never hit it, the handler always won the race there)
                    self._send(f, {"ok": True})
                    self.stop()
                    break
                else:
                    self._send(f, {"ok": False, "error": "unknown op"})
        except OSError:
            pass
        finally:
            try:
                f.close()
            except OSError:
                pass
            try:
                conn.close()
            except OSError:
                pass
            if leased:
                with self._state_lock:
                    self._leases -= 1
                    n = self._leases
                _log(self._dir, "lease released: %d" % n)
                if n == 0:
                    self._maybe_idle_exit()

    def _serve_embed(self, f, req):
        texts = req.get("texts")
        if (not isinstance(texts, list)
                or not all(isinstance(t, str) for t in texts)):
            self._send(f, {"ok": False, "id": req.get("id"),
                           "error": "texts must be a list of strings"})
            return
        try:
            with self._model_lock:
                vecs = self._model.embed(texts, batch_size=32)
            self._last_embed = time.monotonic()
        except Exception as exc:
            _log(self._dir, "embed error: %s: %s" % (type(exc).__name__, exc))
            self._send(f, {"ok": False, "id": req.get("id"),
                           "error": "%s: %s" % (type(exc).__name__, exc)})
            return
        flat = array.array("f")
        for v in vecs:
            flat.extend(v)
        self._send(f, {"ok": True, "id": req.get("id"), "fmt": "f32le-b64",
                       "data": base64.b64encode(flat.tobytes())
                       .decode("ascii")})

    @staticmethod
    def _send(f, obj):
        f.write((json.dumps(obj) + "\n").encode("utf-8"))
        f.flush()

    # -- idle exit --

    def _maybe_idle_exit(self):
        # Idle policy (EMBED_DAEMON_IDLE_MINUTES): 0 = exit as soon as the
        # last lease is released (the MCP-like lifecycle the owner chose on
        # 2027-01-02), >0 = a grace period in minutes, <0 = never.
        if self._idle < 0:
            return
        if self._idle == 0:
            self._exit_if_idle()
            return
        self._idle_cancel.clear()
        threading.Thread(target=self._idle_run, daemon=True).start()

    def _exit_if_idle(self):
        # A hello racing this check is safe either way: the state lock makes
        # the leases==0 check and the hello's increment mutually exclusive,
        # and a client that connected to a dying daemon just reconnects.
        with self._state_lock:
            if self._leases == 0:
                self.stop()

    def _idle_run(self):
        if self._idle_cancel.wait(self._idle * 60):
            return
        self._exit_if_idle()

    def _traffic_watch(self):
        # P18: exit this many seconds after the last embedded request even
        # with live leases — the card belongs to whoever needs it (the
        # owner's Comfy workflow); the next index operation respawns us.
        while not self._stopping.wait(0.5):
            if time.monotonic() - self._last_embed >= self._idle_secs:
                _log(self._dir, "daemon idle exit: no embed traffic for %s s"
                                % self._idle_secs)
                self.stop()
                return


def serve():
    """--serve: build the model, publish state, serve until stopped."""
    try:
        srv = DaemonServer()
        info = srv.start()
    except Exception:
        import traceback
        traceback.print_exc()
        sys.stderr.flush()
        return 2
    sys.stderr.write("[daemon] ready: port %d model %s provider %s "
                     "device %s dim %d\n"
                     % (info["port"], info["model"], info["provider"],
                        info["device"], info["dim"]))
    sys.stderr.flush()
    srv.wait()
    sys.stderr.write("[daemon] stopped\n")
    sys.stderr.flush()
    return 0


def main(argv=None):
    argv = sys.argv[1:] if argv is None else list(argv)
    if "--stop" in argv:
        if _read_state() is None:
            print("not running")
            return 0
        ok = DaemonClient().stop()
        print("stopped" if ok else "stop failed (stale state?)")
        return 0 if ok else 1
    if "--status" in argv:
        print(status_text())
        return 0
    if argv and argv[0] != "--serve":
        sys.stderr.write("usage: python -m semantic_memory.embed_daemon "
                         "[--serve | --stop | --status]\n")
        return 2
    return serve()


if __name__ == "__main__":
    sys.exit(main())
