r"""Paths, model and limits for semantic-memory.

The project root is the process working directory: there live memory\*.md — the
single source of memory. The per-root code index is disposable and lives in the
XDG cache by default; an existing legacy .indexes/<hash>.db is still used until
migrated. The model cache .models stays next to the package, shared by all
projects. Paths can be overridden with SEMANTIC_MEMORY_MEMORY_DIR,
SEMANTIC_MEMORY_INDEX_DIR and SEMANTIC_MEMORY_DB.
"""

import hashlib
import os
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
MEMORY_DIR = os.environ.get("SEMANTIC_MEMORY_MEMORY_DIR") or os.path.join(os.getcwd(), "memory")
DB = os.environ.get("SEMANTIC_MEMORY_DB")  # override: one shared file for all roots


def xdg_cache_home():
    value = os.environ.get("XDG_CACHE_HOME")
    if value:
        return os.path.abspath(os.path.expanduser(value))
    return os.path.join(os.path.expanduser("~"), ".cache")


def _root_key(root):
    return hashlib.sha256(os.path.abspath(root).encode("utf-8")).hexdigest()[:16]


def index_dir(root):
    """Directory for one root's index: XDG cache or SEMANTIC_MEMORY_INDEX_DIR."""
    explicit = os.environ.get("SEMANTIC_MEMORY_INDEX_DIR")
    if explicit:
        return os.path.abspath(os.path.expanduser(explicit))
    return os.path.join(xdg_cache_home(), "semantic-memory", _root_key(root))


def cache_db_path(root):
    """Cache index file for one root; independent of the legacy fallback."""
    return os.path.join(index_dir(root), _root_key(root) + ".db")


def legacy_index_dir(root):
    return os.path.join(os.path.abspath(root), ".indexes")


def legacy_db_path(root):
    return os.path.join(legacy_index_dir(root), _root_key(root) + ".db")


def using_legacy(root):
    """True when the old in-worktree DB exists and no cache DB shadows it."""
    if DB or os.environ.get("SEMANTIC_MEMORY_INDEX_DIR"):
        return False
    return (os.path.exists(legacy_db_path(root))
            and not os.path.exists(cache_db_path(root)))


_WARNED_LEGACY = set()


def warn_legacy(root):
    """One stderr warning per root when the legacy in-worktree DB is active."""
    key = os.path.abspath(root)
    if key in _WARNED_LEGACY or not using_legacy(root):
        return
    _WARNED_LEGACY.add(key)
    print("warning: semantic-memory is using a legacy in-worktree index at .indexes/",
          file=sys.stderr)
    print("Run `semantic-memory migrate-index --to-xdg` or add .indexes/ to your ignore rules.",
          file=sys.stderr)


def db_path(root):
    """Index file per code root.

    The default is $XDG_CACHE_HOME/semantic-memory/<hash>/<hash>.db. If only the
    old <root>/.indexes/<hash>.db exists, it is used until `migrate-index` moves
    it. SEMANTIC_MEMORY_DB sets one shared file for all roots and wins over both.
    """
    if DB:
        return DB
    if using_legacy(root):
        return legacy_db_path(root)
    return cache_db_path(root)


# Deprecated compatibility alias; new code uses index_dir(root) or db_path(root).
INDEX_DIR = os.environ.get("SEMANTIC_MEMORY_INDEX_DIR") or index_dir(os.getcwd())
MODEL_CACHE = os.environ.get("SEMANTIC_MEMORY_MODEL_CACHE") or os.path.join(ROOT, ".models")
MODEL_NAME = os.environ.get(
    "SEMANTIC_MEMORY_MODEL",
    "sentence-transformers/paraphrase-multilingual-MiniLM-L12-v2",
)

DEFAULT_TOPIC = "flow"
TOPIC_SPAN = 1000000          # stable id range for a fact topic
SYMBOL_ID_BASE = 10_000_000   # code symbol ids start after the fact ids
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
# Above this many symbols the brute-force vector scan deserves a warning.
ANN_WARN = 50_000

MAX_EMBED_CHARS = 900         # embedding: signature + docstring + start of body
MAX_BODY_CHARS = 4000         # symbol body returned to the LLM
MAX_FILE_BYTES = 220_000
MAX_EXTENT_LINES = 400
# A symbol miss may inspect files the index has not seen (or has since changed),
# but only up to these bounds. The scan runs only on a miss, never on normal search.
MISS_SCAN_FILES = int(os.environ.get("SEMANTIC_MEMORY_MISS_SCAN_FILES", "2000"))
MISS_SCAN_BYTES = int(os.environ.get("SEMANTIC_MEMORY_MISS_SCAN_BYTES", "200000"))

SKIP_DIRS = {
    ".git", ".venv", "venv", "node_modules", "dist", "build", "out", "target",
    "__pycache__", ".models", ".next", ".cache", ".tox", "vendor", ".idea",
    ".vscode", "coverage", ".pytest_cache", "memory",
}
# Hidden directories worth indexing anyway: project code kept under a dot-directory
# (the OpenCode plugin, CI helpers) is otherwise invisible to code search. Every
# other dot-directory is still skipped, plus everything in SKIP_DIRS.
ALLOW_DOT_DIRS = {".opencode", ".github"}
SKIP_SUFFIXES = {".min.js", ".min.css", ".map", ".bundle.js", ".lock", ".svg",
                 ".png", ".jpg", ".jpeg", ".gif", ".ico", ".woff", ".woff2",
                 ".pdf", ".zip", ".log"}

CODE_EXT = {
    ".py": "python", ".pyi": "python",
    ".js": "javascript", ".jsx": "javascript", ".mjs": "javascript",
    ".cjs": "javascript", ".ts": "typescript", ".tsx": "typescript",
    ".go": "go", ".rs": "rust", ".java": "java", ".cs": "csharp",
    ".c": "c", ".h": "c", ".cpp": "cpp", ".cc": "cpp", ".cxx": "cpp",
    ".hpp": "cpp", ".rb": "ruby", ".php": "php",
}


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
