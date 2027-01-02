r"""Paths, model and limits for semantic-memory.

The project root is the process working directory: there live memory\*.md — the
single source of memory. The per-root code index is disposable and lives in the
XDG cache. The model cache .models stays next to the package, shared by all
projects. Paths can be overridden with SEMANTIC_MEMORY_MEMORY_DIR,
SEMANTIC_MEMORY_INDEX_DIR and SEMANTIC_MEMORY_DB.
"""

import hashlib
import os
import re

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
MEMORY_DIR = os.environ.get("SEMANTIC_MEMORY_MEMORY_DIR") or os.path.join(os.getcwd(), "memory")
DB = os.environ.get("SEMANTIC_MEMORY_DB")  # override: one shared file for all roots


def _root_key(root):
    return hashlib.sha256(os.path.abspath(root).encode("utf-8")).hexdigest()[:16]


def index_dir(root):
    """Directory for one root's index: SEMANTIC_MEMORY_INDEX_DIR or the XDG cache."""
    explicit = os.environ.get("SEMANTIC_MEMORY_INDEX_DIR")
    if not explicit:
        cache = os.environ.get("XDG_CACHE_HOME") or os.path.join(os.path.expanduser("~"), ".cache")
        explicit = os.path.join(cache, "semantic-memory", _root_key(root))
    return os.path.abspath(os.path.expanduser(explicit))


def db_path(root):
    """Index file for one code root: <hash>/<hash>.db inside index_dir(root).

    SEMANTIC_MEMORY_DB names one shared file for all roots and wins over the
    per-root location.
    """
    return DB or os.path.join(index_dir(root), _root_key(root) + ".db")


MODEL_CACHE = os.environ.get("SEMANTIC_MEMORY_MODEL_CACHE") or os.path.join(ROOT, ".models")
# Default embedding model: multilingual, 1024-dim (Qwen3-Embedding-0.6B via
# fastembed). Vector semantics and dimension belong to the model: switching it
# (default or env) changes what cosine means, so db.connect() stamps the model
# name in meta and resets the disposable index on mismatch — vectors of two
# models can never share a table.
MODEL_NAME = os.environ.get(
    "SEMANTIC_MEMORY_MODEL",
    "Qwen/Qwen3-Embedding-0.6B",
)

DEFAULT_TOPIC = "flow"
TOPIC_SPAN = 1000000          # stable id range for a fact topic
MAX_TOPIC_BULLETS = 200       # cap on active bullets; older ones move to ## Archive

# Retrieval quality: a fact found only by vector rank must be at least this similar
# to the query, otherwise a nonsense query injects unrelated memory.
MIN_VECTOR_SIM = float(os.environ.get("SEMANTIC_MEMORY_MIN_SIM", "0.45"))
# A vector-only hit with no shared query token needs stronger evidence than a
# moderate cosine: gibberish can score 0.5 against an unrelated short bullet.
MIN_VECTOR_STRONG_SIM = float(os.environ.get("SEMANTIC_MEMORY_STRONG_SIM", "0.70"))
# Two bullets in one topic above this cosine or with identical normalized text
# are considered the same fact.
DEDUPE_SIM = float(os.environ.get("SEMANTIC_MEMORY_DEDUPE_SIM", "0.92"))
# `memory_lint` marks facts older than this as stale candidates.
STALE_DAYS = int(os.environ.get("SEMANTIC_MEMORY_STALE_DAYS", "180"))
# Above this many symbols the vector scan deserves a warning.
ANN_WARN = 50_000
# P2.3 vector-search memory policy. Within VEC_CACHE_FLOATS (float32 values,
# ~4 bytes each) a vector table is stacked once per index generation and kept
# in the matrix cache, at most VEC_CACHE_CAP filter variants (LRU eviction).
# Over budget a table is never stacked: it streams through a bounded top-k in
# VEC_STREAM_ROWS-row chunks, so memory stays at one chunk at any index size.
VEC_CACHE_CAP = int(os.environ.get("SEMANTIC_MEMORY_VEC_CACHE_ENTRIES", "4"))
VEC_CACHE_FLOATS = int(os.environ.get("SEMANTIC_MEMORY_VEC_CACHE_FLOATS", "20000000"))
VEC_STREAM_ROWS = int(os.environ.get("SEMANTIC_MEMORY_VEC_STREAM_ROWS", "4096"))
# code_search ranking: hits on test/bench/fixture paths (TEST_PATH_GLOBS) are
# scaled by this in the default ranking — visible, but below comparable source
# hits. scope: "source" excludes them, scope: "tests" searches only them.
CODE_TEST_PENALTY = 0.5

# dupes: two same-named symbols in different files are a copy-paste candidate
# once their normalized bodies are at least this similar. The gate is what
# separates a real copy from a same-named-but-different function. Tuned on a
# full repo scan (592 same-name pairs): known false positives — same name,
# different logic — score <= 0.44 and known near-exact copies score >= 0.62, so
# 0.60 sits in the empty gap. Cosine is deliberately not used: same-name
# embeddings cluster densely in [0.7, 0.9) and the >= 0.9 tail is dominated by
# false positives, so it does not separate copies from noise.
CODE_DUPE_SIM = float(os.environ.get("SEMANTIC_MEMORY_CODE_DUPE_SIM", "0.60"))
# Bound on how many symbols of one name are compared pairwise, so a very common
# name (e.g. __init__ in a huge index) cannot blow the command up to O(n^2).
DUPES_MAX_PER_NAME = int(os.environ.get("SEMANTIC_MEMORY_DUPES_MAX_PER_NAME", "60"))

MAX_EMBED_CHARS = 900         # embedding: signature + docstring + start of body
MAX_BODY_CHARS = 4000         # symbol body returned to the LLM
# Shared line budget for all symbol bodies in one `symbol` tool call.
SYMBOL_RESULT_MAX_LINES = int(
    os.environ.get("SEMANTIC_MEMORY_SYMBOL_RESULT_MAX_LINES", "160"))
# code_search previews: bounded so previews stay previews, not a file dump.
CODE_PREVIEW_MAX_LINES = int(
    os.environ.get("SEMANTIC_MEMORY_CODE_PREVIEW_MAX_LINES", "12"))
CODE_PREVIEW_MAX_TOP = int(
    os.environ.get("SEMANTIC_MEMORY_CODE_PREVIEW_MAX_TOP", "3"))
MAX_FILE_BYTES = 220_000
# P8: markdown gets its own, larger cap — a decision registry is legitimately
# large prose (tg-cli's PROPOSALS.md is ~885 KB), while >220 KB *code* is
# generated/minified junk and stays capped (decision 4).
MD_MAX_FILE_BYTES = int(
    os.environ.get("SEMANTIC_MEMORY_MD_MAX_FILE_BYTES", "2000000"))
MAX_EXTENT_LINES = 400


def size_limit(ext):
    """Per-extension indexing size cap (decision 4: limit-by-extension)."""
    return MD_MAX_FILE_BYTES if ext == ".md" else MAX_FILE_BYTES
# P9: texts per embed.embed call during indexing. Bounding the batch keeps
# each chunk's work (and the lost work on an interrupt) small, commits stay
# frequent enough for progress to be observable, and fastembed batching stays
# efficient (per-file chunks would be too small: ~17 symbols/file on tg-cli).
EMBED_CHUNK = 128
# P15: smallest indexing run that earns the ephemeral VRAM window
# (SEMANTIC_MEMORY_EMBED_DEVICE=ephemeral). Building the CUDA session costs
# seconds (model parse + host-to-device upload); below this many texts the
# CPU master finishes first, so tiny re-indexes never touch VRAM. Measured
# break-even on RTX 5070 Ti + Qwen3-0.6B: ~30 texts (GPU 146.7 texts/s vs
# CPU 8.4, window build ~3 s).
VRAM_WINDOW_MIN_TEXTS = int(os.environ.get("SEMANTIC_MEMORY_VRAM_MIN_TEXTS", "32"))
# P17: shared embedding daemon (SEMANTIC_MEMORY_EMBED_DEVICE=daemon). One
# process owns the model and every MCP server connects instead of building
# its own copy. EMBED_DAEMON_DIR overrides the state/log location
# (XDG cache/semantic-memory/embed-daemon otherwise); IDLE_MINUTES is the
# quiet period after the last client lease before the daemon exits and
# returns the VRAM (0 = stay until stopped); SPAWN_TIMEOUT bounds how long
# a client waits for a freshly spawned daemon (Qwen3 load is ~10-20 s).
EMBED_DAEMON_DIR = os.environ.get("SEMANTIC_MEMORY_EMBED_DAEMON_DIR")
EMBED_DAEMON_IDLE_MINUTES = float(
    os.environ.get("SEMANTIC_MEMORY_EMBED_DAEMON_IDLE_MINUTES", "0"))
# P18: traffic-idle exit — the daemon shuts down this many seconds after
# the last embedded request even with live leases (owner decision
# 2027-01-02: the card comes back between work bursts; index operations
# respawn it on demand). <0 disables the timer.
EMBED_DAEMON_IDLE_SECONDS = float(
    os.environ.get("SEMANTIC_MEMORY_EMBED_DAEMON_IDLE_SECONDS", "20"))
EMBED_DAEMON_SPAWN_TIMEOUT = float(
    os.environ.get("SEMANTIC_MEMORY_EMBED_DAEMON_SPAWN_TIMEOUT", "120"))
# A symbol miss may inspect files the index has not seen (or has since changed),
# but only up to these bounds. The scan runs only on a miss, never on normal search.
MISS_SCAN_FILES = int(os.environ.get("SEMANTIC_MEMORY_MISS_SCAN_FILES", "2000"))
MISS_SCAN_BYTES = int(os.environ.get("SEMANTIC_MEMORY_MISS_SCAN_BYTES", "200000"))

# text_search bounds: the live walk is capped so one call cannot flood the LLM.
TEXT_SEARCH_MAX_MATCHES = int(
    os.environ.get("SEMANTIC_MEMORY_TEXT_MAX_MATCHES", "100"))
TEXT_SEARCH_MAX_CHARS = int(
    os.environ.get("SEMANTIC_MEMORY_TEXT_MAX_CHARS", "32768"))
TEXT_SEARCH_MAX_FILE_BYTES = int(
    os.environ.get("SEMANTIC_MEMORY_TEXT_MAX_FILE_BYTES", "1000000"))
# A single line (minified js, a source map) is clipped to this in the output.
TEXT_SEARCH_LINE_CHARS = 400
# Bytes sniffed for a NUL to classify a file as binary before searching it.
TEXT_SEARCH_BINARY_SNIFF = 8192

def _env_list(name, default=()):
    """Comma-separated env var → list of stripped, non-empty entries.

    Unset falls back to `default`; a set-but-empty value means "no entries".
    """
    raw = os.environ.get(name)
    if raw is None:
        return list(default)
    return [p.strip() for p in raw.split(",") if p.strip()]


SKIP_DIRS = {
    ".git", ".venv", "venv", "node_modules", "dist", "build", "out", "target",
    "__pycache__", ".models", ".next", ".cache", ".tox", "vendor", ".idea",
    ".vscode", "coverage", ".pytest_cache", "memory",
}
# Hidden directories worth indexing anyway: project code kept under a dot-directory
# (the OpenCode plugin, CI helpers) is otherwise invisible to code search. Every
# other dot-directory is still skipped, plus everything in SKIP_DIRS.
# SEMANTIC_MEMORY_INDEX_DOT_DIRS overrides the list; an empty value indexes none.
ALLOW_DOT_DIRS = set(_env_list("SEMANTIC_MEMORY_INDEX_DOT_DIRS",
                               (".opencode", ".github")))


def dot_dirs_note():
    """Which dot-directories the index covers, for empty-result hints."""
    if not ALLOW_DOT_DIRS:
        return "No dot-directories are indexed"
    names = ", ".join(sorted(ALLOW_DOT_DIRS))
    return "Among dot-directories only %s %s indexed" % (
        names, "is" if len(ALLOW_DOT_DIRS) == 1 else "are")
SKIP_SUFFIXES = {".min.js", ".min.css", ".map", ".bundle.js", ".lock", ".svg",
                 ".png", ".jpg", ".jpeg", ".gif", ".ico", ".woff", ".woff2",
                 ".pdf", ".zip", ".log"}

CODE_EXT = {
    ".py": "python", ".pyi": "python",
    ".js": "javascript", ".jsx": "javascript", ".mjs": "javascript",
    ".cjs": "javascript", ".ts": "typescript", ".tsx": "typescript",
    ".go": "go", ".rs": "rust", ".java": "java", ".cs": "csharp",
    ".c": "c", ".h": "c", ".cpp": "cpp", ".cc": "cpp", ".cxx": "cpp",
    ".hpp": "cpp", ".rb": "ruby", ".php": "php", ".kt": "kotlin",
    ".kts": "kotlin",
    # P8: markdown documents join the symbol index as sections (one heading
    # = one symbol). memory/*.md stays out via SKIP_DIRS — the facts layer
    # owns those files; this is for the rest of the tree (decision registries,
    # docs). See codeparse._parse_markdown.
    ".md": "markdown",
}


def _env_ext_map(name):
    """SEMANTIC_MEMORY_INDEX_EXT: `.ext=language` pairs, leading dot optional.

    Extra extensions let the symbol index cover languages beyond CODE_EXT.
    A language with no dedicated parser falls back to generic line-based
    parsing, so these are best-effort definitions, not full grammars.
    """
    out = {}
    for pair in _env_list(name):
        ext, _, lang = pair.partition("=")
        ext, lang = ext.strip().lower(), lang.strip()
        if ext and not ext.startswith("."):
            ext = "." + ext
        if ext.startswith(".") and lang:
            out[ext] = lang
    return out


CODE_EXT.update(_env_ext_map("SEMANTIC_MEMORY_INDEX_EXT"))


def safe_path(root, rel):
    """Absolute path inside root for a user-supplied relative path, else None.

    Rejects absolute paths, `~`, `..` escapes and symlinks that resolve outside
    the root. Used by file_read/index_rebuild so a tool argument cannot read or
    walk the rest of the filesystem.
    """
    if not rel:
        return None
    p = str(rel).replace("\\", "/")
    if p.startswith("~") or os.path.isabs(p):
        return None
    base = os.path.realpath(root)
    full = os.path.realpath(os.path.join(base, p))
    try:
        if os.path.commonpath([base, full]) != base:
            return None
    except ValueError:  # different drives on Windows
        return None
    return full


def glob_regex(glob):
    """User glob → regex on the root-relative path.

    `**` crosses directory separators, `*` and `?` do not. A glob without a
    separator ("*.yml") matches at any depth, like a basename pattern.
    """
    glob = str(glob).replace("\\", "/")
    while glob.startswith("./"):
        glob = glob[2:]
    glob = glob.lstrip("/")
    out = []
    i = 0
    while i < len(glob):
        if glob.startswith("**/", i):
            out.append("(?:[^/]+/)*")
            i += 3
        elif glob.startswith("**", i):
            out.append(".*")
            i += 2
        elif glob[i] == "*":
            out.append("[^/]*")
            i += 1
        elif glob[i] == "?":
            out.append("[^/]")
            i += 1
        else:
            out.append(re.escape(glob[i]))
            i += 1
    pat = "".join(out)
    if "/" not in glob:
        pat = "(?:[^/]*/)*" + pat
    return re.compile(pat + "$")


# Symbol-index coverage: optional comma-separated globs with the same syntax
# as text_search's glob, matched against paths relative to the walked root.
# INCLUDE narrows the walk to matching paths, EXCLUDE removes them (exclude
# wins). Unset or empty means no restriction; the directory gates (SKIP_DIRS,
# ALLOW_DOT_DIRS) still apply. text_search ignores these: it is the broad
# coverage layer for everything the symbol index does not take.
INDEX_INCLUDE_GLOBS = _env_list("SEMANTIC_MEMORY_INDEX_INCLUDE")
INDEX_EXCLUDE_GLOBS = _env_list("SEMANTIC_MEMORY_INDEX_EXCLUDE")
INDEX_INCLUDE_RES = [glob_regex(g) for g in INDEX_INCLUDE_GLOBS]
INDEX_EXCLUDE_RES = [glob_regex(g) for g in INDEX_EXCLUDE_GLOBS]


def coverage_note():
    """Human-readable active include/exclude globs, or "" when unset."""
    parts = []
    if INDEX_INCLUDE_GLOBS:
        parts.append("include: " + ", ".join(INDEX_INCLUDE_GLOBS))
    if INDEX_EXCLUDE_GLOBS:
        parts.append("exclude: " + ", ".join(INDEX_EXCLUDE_GLOBS))
    return "; ".join(parts)


# Paths that look like tests, benchmarks or fixtures. code_search deprioritizes
# them in the default ranking, excludes them with scope: "source" and searches
# only them with scope: "tests". Same glob semantics as the glob/excludeGlob
# arguments; a pattern with "/" is root-anchored, the rest match at any depth.
TEST_PATH_GLOBS = (
    "**/tests/**", "**/test/**", "**/__tests__/**", "**/spec/**",
    "**/bench/**", "**/benches/**", "**/benchmarks/**",
    "**/fixtures/**", "**/testdata/**",
    "test_*.py", "*_test.py", "*_test.go", "conftest.py",
    "*.test.js", "*.test.jsx", "*.test.ts", "*.test.tsx",
    "*.spec.js", "*.spec.jsx", "*.spec.ts", "*.spec.tsx",
    "*_spec.rb", "*_test.rb", "*Test.php", "*Tests.cs", "**/*.Tests/**",
)
# One anchored regex over TEST_PATH_GLOBS, shared by the Python check and the
# SQL REGEXP filter so both agree on what a test path is.
TEST_PATH_RE = re.compile(
    "^(?:" + "|".join(glob_regex(g).pattern for g in TEST_PATH_GLOBS) + ")$")


def is_test_path(rel):
    """True when a root-relative path looks like a test/bench/fixture path."""
    return TEST_PATH_RE.search(rel) is not None
