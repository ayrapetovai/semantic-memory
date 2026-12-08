#!/usr/bin/env python3
r"""Uninstall semantic-memory: the OpenCode config entries, the plugin copies, the pip
package, and the data it produced. Dry run by default; --apply performs the removals.

Cross-platform replacement for uninstall.sh: same flags, same plan, pure stdlib,
runs on Windows and Linux/macOS with any Python 3.8+.

  python uninstall.py                    show the plan, change nothing
  python uninstall.py --apply            config entries, plugin copies, pip uninstall, cached index DBs
  python uninstall.py --apply --purge    also .venv/, .models/, and memory/
  python uninstall.py --apply --global   also edit ~/.config/opencode/opencode.json(c)
  python uninstall.py --apply --config other/opencode.jsonc --keep-plugin --no-kill

Config targets default to this project's .opencode/opencode.json(c) plus any --config
paths; both the .json and .jsonc names OpenCode accepts are recognized.
The global config is only touched with --global, since it affects every project.
memory/ and .models/ are never removed without --purge or --remove-memory: memory/*.md
holds the facts distilled from past sessions, and deleting it cannot be undone.
Config edits are reversible: each edited file is copied to <file>.uninstall-backup first.
"""

import argparse
import difflib
import os
import re
import shutil
import signal
import subprocess
import sys
import tarfile
import tempfile
import time

NAME = "semantic-memory"
ROOT = os.path.dirname(os.path.abspath(__file__))
HOME = os.path.expanduser("~")
CACHE_HOME = os.environ.get("XDG_CACHE_HOME") or os.path.join(HOME, ".cache")
INDEX_CACHE = os.path.join(CACHE_HOME, NAME)
GLOBAL_CONFIG = os.path.join(HOME, ".config", "opencode", "opencode.jsonc")
REPO_CONFIG = os.path.join(ROOT, ".opencode", "opencode.jsonc")
PLUGIN_REL = os.path.join(".opencode", "plugins", NAME)


def config_variants(path):
    """The config file names OpenCode accepts at one location: the given
    opencode.jsonc plus its opencode.json twin. Only the ones that exist are
    touched, so a project using either name is cleaned."""
    twin = os.path.splitext(path)[0] + ".json"
    return [path, twin] if twin != path else [path]

IS_WIN = os.name == "nt"
VENV_PY = os.path.join(ROOT, ".venv", "Scripts", "python.exe") if IS_WIN else \
    os.path.join(ROOT, ".venv", "bin", "python")


def pick_python():
    """Python with pip that can uninstall the package: the venv if it exists."""
    if os.path.isfile(VENV_PY):
        return VENV_PY
    return sys.executable or "python3"


def running_inside(venv_dir):
    """True when the current interpreter's executable lives inside venv_dir."""
    exe = os.path.abspath(sys.executable or "")
    prefix = os.path.abspath(venv_dir) + os.sep
    if IS_WIN:  # Windows paths are case-insensitive
        exe, prefix = exe.lower(), prefix.lower()
    return bool(exe) and exe.startswith(prefix)


# ---------------------------------------------------------------- plan/apply runner

class Plan:
    def __init__(self, apply):
        self.apply = apply

    def run(self, label, fn):
        """Print what a step would do, and do it only under --apply."""
        if self.apply:
            print("  do   %s" % label)
            fn()
        else:
            print("  plan %s" % label)


# ---------------------------------------------------------------- process handling

def _is_server_cmd(cmd):
    """True for the MCP server and the plugin bridge, and nothing else.

    Anchored forms only: a mention of the file inside `python -c` code is not
    the server, and `pgrep -f`-style loose matching would hit shells that
    merely mention the name.
    """
    if not cmd:
        return False
    if " -c " in cmd:
        return False
    # Unquoted and quoted forms: Windows quotes paths with spaces, so the
    # script name can end the line, be followed by arguments, or sit in quotes.
    # Lookarounds keep a longer name (myrun_mcp.py) from matching.
    if re.search(r'(?<![\w.])run_mcp\.py(?![\w.])', cmd):
        return True
    if " -m semantic_memory.bridge" in cmd:
        return True
    return False


def _is_python_bin(bin_path):
    base = os.path.basename(bin_path).lower()
    return base in ("python", "python3", "python.exe", "pythonw") or \
        base.startswith("python")


def _windows_processes():
    """(pid, cmdline) of python processes via the native API, no PowerShell.

    Toolhelp32 enumerates pid + image name; the command line is read from the
    target's PEB (ProcessParameters.CommandLine), the documented layout. A
    process we cannot open is skipped, like the sh version skips what ps does
    not show.
    """
    import ctypes
    from ctypes import wintypes

    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    ntdll = ctypes.WinDLL("ntdll")
    TH32CS_SNAPPROCESS = 0x00000002
    ACCESS = 0x0400 | 0x0010  # PROCESS_QUERY_INFORMATION | PROCESS_VM_READ
    INVALID = ctypes.c_void_p(-1).value

    class PROCESSENTRY32W(ctypes.Structure):
        _fields_ = [("dwSize", wintypes.DWORD),
                    ("cntUsage", wintypes.DWORD),
                    ("th32ProcessID", wintypes.DWORD),
                    ("th32DefaultHeapID", ctypes.c_void_p),
                    ("th32ModuleID", wintypes.DWORD),
                    ("cntThreads", wintypes.DWORD),
                    ("th32ParentProcessID", wintypes.DWORD),
                    ("pcPriClassBase", wintypes.LONG),
                    ("dwFlags", wintypes.DWORD),
                    ("szExeFile", wintypes.WCHAR * 260)]

    class PROCESS_BASIC_INFORMATION(ctypes.Structure):
        _fields_ = [("Reserved1", ctypes.c_void_p),
                    ("PebBaseAddress", ctypes.c_void_p),
                    ("Reserved2", ctypes.c_void_p * 2),
                    ("UniqueProcessId", ctypes.c_void_p),
                    ("Reserved3", ctypes.c_void_p)]

    kernel32.CreateToolhelp32Snapshot.restype = wintypes.HANDLE
    kernel32.CreateToolhelp32Snapshot.argtypes = [wintypes.DWORD, wintypes.DWORD]
    kernel32.Process32FirstW.argtypes = [wintypes.HANDLE,
                                         ctypes.POINTER(PROCESSENTRY32W)]
    kernel32.Process32NextW.argtypes = [wintypes.HANDLE,
                                        ctypes.POINTER(PROCESSENTRY32W)]
    kernel32.OpenProcess.restype = wintypes.HANDLE
    kernel32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    kernel32.ReadProcessMemory.argtypes = [wintypes.HANDLE, ctypes.c_void_p,
                                           ctypes.c_void_p, ctypes.c_size_t,
                                           ctypes.POINTER(ctypes.c_size_t)]
    kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
    kernel32.IsWow64Process.argtypes = [wintypes.HANDLE,
                                        ctypes.POINTER(wintypes.BOOL)]
    ntdll.NtQueryInformationProcess.argtypes = [wintypes.HANDLE, wintypes.ULONG,
                                                ctypes.c_void_p, wintypes.ULONG,
                                                ctypes.POINTER(wintypes.ULONG)]

    def read_mem(handle, addr, size):
        buf = ctypes.create_string_buffer(size)
        got = ctypes.c_size_t(0)
        if not kernel32.ReadProcessMemory(handle, ctypes.c_void_p(addr), buf,
                                          size, ctypes.byref(got)):
            return None
        return buf.raw[:got.value]

    def command_line(handle):
        """Command line of one open process via its PEB, or None."""
        pbi = PROCESS_BASIC_INFORMATION()
        ret = wintypes.ULONG(0)
        status = ntdll.NtQueryInformationProcess(
            handle, 0, ctypes.byref(pbi), ctypes.sizeof(pbi), ctypes.byref(ret))
        if status != 0 or not pbi.PebBaseAddress:
            return None
        wow = wintypes.BOOL(False)
        if not kernel32.IsWow64Process(handle, ctypes.byref(wow)):
            return None
        if wow.value:  # 32-bit target: 4-byte pointers, lower offsets
            pp_off, cl_off, ptr = 0x10, 0x40, 4
        else:
            pp_off, cl_off, ptr = 0x20, 0x70, 8
        pp = read_mem(handle, pbi.PebBaseAddress + pp_off, ptr)
        if not pp:
            return None
        pp_addr = int.from_bytes(pp, "little")
        # UNICODE_STRING: Length(2) MaximumLength(2) then the buffer pointer.
        # The pointer sits at offset 8 on x64 (2+2+4 padding) and 4 on x86,
        # i.e. at offset ptr in both cases.
        us = read_mem(handle, pp_addr + cl_off, 2 * ptr)
        if not us:
            return None
        length = int.from_bytes(us[0:2], "little")
        buf_addr = int.from_bytes(us[ptr:2 * ptr], "little")
        if not length or not buf_addr:
            return None
        raw = read_mem(handle, buf_addr, length)
        if raw is None:
            return None
        return raw.decode("utf-16-le", "replace")

    snapshot = kernel32.CreateToolhelp32Snapshot(TH32CS_SNAPPROCESS, 0)
    if not snapshot or snapshot == INVALID:
        raise RuntimeError("CreateToolhelp32Snapshot failed")
    found = []
    try:
        entry = PROCESSENTRY32W()
        entry.dwSize = ctypes.sizeof(PROCESSENTRY32W)
        ok = kernel32.Process32FirstW(snapshot, ctypes.byref(entry))
        while ok:
            name = entry.szExeFile.lower()
            if name.startswith("python") and name.endswith(".exe"):
                handle = kernel32.OpenProcess(ACCESS, False, entry.th32ProcessID)
                if handle:
                    try:
                        cmd = command_line(handle)
                    finally:
                        kernel32.CloseHandle(handle)
                    if cmd:
                        found.append((entry.th32ProcessID, cmd))
            ok = kernel32.Process32NextW(snapshot, ctypes.byref(entry))
    finally:
        kernel32.CloseHandle(snapshot)
    return found


def server_pids():
    """(pid, cmd) of running MCP server / bridge processes on this machine."""
    found = []
    try:
        if IS_WIN:
            found = [(pid, cmd) for pid, cmd in _windows_processes()
                     if _is_server_cmd(cmd)]
        else:
            out = subprocess.run(["ps", "-eo", "pid=,cmd="],
                                 capture_output=True, text=True, timeout=30)
            for line in out.stdout.splitlines():
                parts = line.strip().split(None, 1)
                if len(parts) != 2 or not parts[0].isdigit():
                    continue
                pid, cmd = int(parts[0]), parts[1]
                bin_path = cmd.split(" ")[0]
                if not _is_python_bin(bin_path):
                    continue
                if _is_server_cmd(cmd):
                    found.append((pid, cmd))
    except (OSError, RuntimeError, subprocess.SubprocessError):
        pass
    return found


def kill_pids(pids):
    for pid, _ in pids:
        try:
            os.kill(pid, signal.SIGTERM)
        except OSError:
            pass


# ---------------------------------------------------------------- plugin copies

def find_plugin_copies():
    """Directories <home>/**/.opencode/plugins/semantic-memory, venvs excluded."""
    copies = []
    target = os.path.join(".opencode", "plugins", NAME)
    for dirpath, dirnames, _ in os.walk(HOME, followlinks=False):
        # prune the venv (as the sh version does) and anything that could loop
        dirnames[:] = [d for d in dirnames
                       if d not in (".venv", "venv", "node_modules")]
        if os.path.isdir(os.path.join(dirpath, target)):
            copies.append(os.path.join(dirpath, target))
    return sorted(copies)


def git_tracked(rel):
    """True when rel is tracked by git in ROOT (the repo copy is versioned)."""
    try:
        r = subprocess.run(["git", "-C", ROOT, "ls-files", "--error-unmatch",
                            os.path.join(*rel.split(os.sep))],
                           capture_output=True, timeout=30)
        return r.returncode == 0
    except (OSError, subprocess.SubprocessError):
        return False


def remove_plugin_copy(plan, copy):
    repo_copy = os.path.abspath(copy) == os.path.abspath(
        os.path.join(ROOT, PLUGIN_REL))
    if repo_copy and git_tracked(PLUGIN_REL):
        # -f: the copy goes away either way, and without it a locally modified
        # file would make git rm refuse and leave the tree half-removed.
        plan.run("git rm %s" % copy,
                 lambda: subprocess.run(["git", "-C", ROOT, "rm", "-r", "--quiet", "-f",
                                         os.path.join(*PLUGIN_REL.split(os.sep))],
                                        check=False))
    else:
        plan.run("delete %s" % copy, lambda: shutil.rmtree(copy, ignore_errors=True))


# ---------------------------------------------------------------- config editing
# The same JSONC surgery the sh script embeds as a heredoc, kept as functions.

key = '"%s"' % NAME
bare = NAME.strip('"')
ws = " \t\r\n"
plugins_re = re.compile(r'"plugins?"\s*:\s*\[')


def comment_ranges(text):
    """(start, end) spans of // and /* */ comments, strings respected."""
    spans = []
    i = 0
    in_str = False
    while i < len(text):
        c = text[i]
        if in_str:
            if c == "\\":
                i += 2
                continue
            if c == '"':
                in_str = False
            i += 1
            continue
        if c == '"':
            in_str = True
            i += 1
            continue
        if text[i:i + 2] == "//":
            start = i
            i += 2
            while i < len(text) and text[i] != "\n":
                i += 1
            spans.append((start, i))
            continue
        if text[i:i + 2] == "/*":
            start = i
            end = text.find("*/", i + 2)
            if end == -1:
                spans.append((start, len(text)))
                break
            spans.append((start, end + 2))
            i = end + 2
            continue
        i += 1
    return spans


def in_comment(spans, i):
    return any(start <= i < end for start, end in spans)


def strip_comments(text):
    """Copy of text with every comment span removed, for the balance guard."""
    for start, end in reversed(comment_ranges(text)):
        text = text[:start] + text[end:]
    return text


def blank_comments(text):
    """Same-length copy of text with comment spans replaced by spaces, so the
    depth scan below never sees brackets that live inside a comment."""
    out = list(text)
    for start, end in comment_ranges(text):
        for j in range(start, end):
            out[j] = " "
    return "".join(out)


def depth_at(text):
    """Brace depth around each offset of comment-blanked text: a top-level key
    of the root object sits at depth 1, anything nested deeper sits above it."""
    lvl = [0] * len(text)
    depth = 0
    in_str = escaped = False
    for i, c in enumerate(text):
        lvl[i] = depth
        if in_str:
            if escaped:
                escaped = False
            elif c == "\\":
                escaped = True
            elif c == '"':
                in_str = False
            continue
        if c == '"':
            in_str = True
        elif c in "{[":
            depth += 1
        elif c in "}]":
            depth -= 1
    return lvl


def plugin_ref(value):
    """True when a package string names this plugin: the bare name or a path
    whose last segment is it. "my-semantic-memory-tool" is a different package
    and must not match."""
    name = value.replace("\\", "/").rstrip("/")
    return name == bare or name.endswith("/" + bare)


def element_references(elem):
    """True when a plugins array element references this plugin: a bare string,
    or an object whose "package" value does. Option values never count, so a
    plugin that merely mentions the name in its options is left alone."""
    text = elem.lstrip()
    if text.startswith('"'):
        end = quoted_end(text, 0)
        return end is not None and plugin_ref(text[1:end - 1])
    lvl = depth_at(blank_comments(elem))
    for m in re.finditer(r'"package"\s*:\s*"', elem):
        if lvl[m.start()] != 1:  # only the element's own package key counts
            continue
        k = m.end() - 1
        end = quoted_end(elem, k)
        if end is not None and plugin_ref(elem[k + 1:end - 1]):
            return True
    return False


def find_key(text):
    """Offset of the first real occurrence of key, ignoring commented-out text, or None."""
    spans = comment_ranges(text)
    pos = 0
    while True:
        i = text.find(key, pos)
        if i == -1:
            return None
        if not in_comment(spans, i):
            return i
        pos = i + len(key)


def match_bracket(text, open_idx):
    """Index of the bracket closing text[open_idx], respecting strings, or None."""
    opener = text[open_idx]
    closer = {"{": "}", "[": "]"}[opener]
    depth = 0
    j = open_idx
    in_str = escaped = False
    while j < len(text):
        c = text[j]
        if in_str:
            if escaped:
                escaped = False
            elif c == "\\":
                escaped = True
            elif c == '"':
                in_str = False
        elif c == '"':
            in_str = True
        elif c == opener:
            depth += 1
        elif c == closer:
            depth -= 1
            if depth == 0:
                return j
        j += 1
    return None


def quoted_end(text, i):
    """Offset just past the quoted string starting at text[i], or None."""
    j = i + 1
    while j < len(text):
        if text[j] == "\\":
            j += 2
            continue
        if text[j] == '"':
            return j + 1
        j += 1
    return None


def array_elements(text, open_idx, close_idx):
    """(start, end) ranges of the top-level elements of an array, or None."""
    elements = []
    j = open_idx + 1
    while j < close_idx:
        if text[j] in ws or text[j] == ",":
            j += 1
            continue
        start = j
        if text[j] in "[{":
            close = match_bracket(text, j)
            if close is None:
                return None
            end = close + 1
        elif text[j] == '"':
            end = quoted_end(text, j)
            if end is None:
                return None
        else:
            end = j
            while end < close_idx and text[end] not in ",\r\n":
                end += 1
        elements.append((start, end))
        j = end
    return elements


def collapse(head, rest):
    """Keep one space where two runs of whitespace met after a removal."""
    if head.endswith((" ", "\t")) and rest.startswith((" ", "\t")):
        return head[:-1] + rest
    if head.endswith("[") and rest.startswith((" ", "\t")):
        return head + rest.lstrip(" \t")
    return head + rest


def remove_span(text, start, end):
    """Drop text[start:end] and the comma that separated it from its neighbours.

    Lines the span owns outright (nothing else on them) are removed whole, so no
    blank line or dangling comma is left behind.
    """
    line_start = text.rfind("\n", 0, start) + 1
    line_end = text.find("\n", end)
    if line_end == -1:
        line_end = len(text)
    alone = text[line_start:start].strip() == "" and text[end:line_end].strip() in ("", ",")
    j = end
    while j < len(text) and text[j] in ws:
        j += 1
    comma_after = j < len(text) and text[j] == ","
    if comma_after and alone:
        return text[:line_start] + text[line_end + 1:]
    if comma_after:
        return collapse(text[:start], text[j + 1:])
    # Nothing but the closing bracket follows, so this was the last entry and the
    # comma before it is now a trailing comma.
    k = line_start if alone else start
    spans = comment_ranges(text)
    while k > 0 and (text[k - 1] in ws or in_comment(spans, k - 1)):
        k -= 1
    if alone:
        # The element owns its line: drop the line and its terminator. With a comma
        # before it, drop that too but keep any comment in between.
        if k > 0 and text[k - 1] == ",":
            return text[:k - 1] + text[k:line_start] + text[line_end + 1:]
        return text[:line_start] + text[line_end + 1:]
    if k > 0 and text[k - 1] == ",":
        return collapse(text[:k - 1], text[end:])
    return collapse(text[:start], text[end:])


def strip_plugins(text):
    """Drop plugin array elements referencing the plugin, top level only: a
    nested "plugins" array (a comment, a string, or another object's key) is
    never touched, and only exact name/path references count."""
    out = text
    while True:
        spans = comment_ranges(out)
        lvl = depth_at(blank_comments(out))
        found = None
        for m in plugins_re.finditer(out):
            if not in_comment(spans, m.start()) and lvl[m.start()] == 1:
                found = m
                break
        if found is None:
            return out
        open_idx = found.end() - 1
        close_idx = match_bracket(out, open_idx)
        if close_idx is None:
            return out
        elements = array_elements(out, open_idx, close_idx)
        if elements is None:
            return out
        targets = [span for span in elements
                   if element_references(out[span[0]:span[1]])]
        if not targets:
            return out
        before = out
        for start, end in reversed(targets):
            out = remove_span(out, start, end)
        if out == before:
            return out  # nothing removable: stop rather than loop


def strip_entry(text):
    """Remove the first entry named key: an object or string value, or an array element."""
    i = find_key(text)
    if i is None:
        return None
    j = i + len(key)
    while j < len(text) and text[j] in ws:
        j += 1
    if j >= len(text):
        return None
    if text[j] == ":":
        k = j + 1
        while k < len(text) and text[k] in ws:
            k += 1
        if k >= len(text):
            return None
        if text[k] == "{":
            close = match_bracket(text, k)
            if close is None:
                return None
            return remove_span(text, i, close + 1)
        if text[k] == '"':
            end = quoted_end(text, k)
            if end is None:
                return None
            return remove_span(text, i, end)
        return None
    if text[j] in (",", "]", "}") or text[j] in ws:
        k = i
        while k > 0 and text[k - 1] in ws:
            k -= 1
        if k > 0 and text[k - 1] == ":":  # a string value, not an array element
            return None
        return remove_span(text, i, i + len(key))
    return None


def balanced(text):
    """Balanced braces and brackets outside strings and comments: the guard
    before writing a config back."""
    depth = 0
    in_str = escaped = False
    for c in strip_comments(text):
        if in_str:
            if escaped:
                escaped = False
            elif c == "\\":
                escaped = True
            elif c == '"':
                in_str = False
            continue
        if c == '"':
            in_str = True
        elif c in "{[":
            depth += 1
        elif c in "}]":
            depth -= 1
            if depth < 0:
                return False
    return depth == 0 and not in_str


def read_utf8(path):
    """File contents, or None when the file cannot be read as UTF-8 (a legacy
    code page on Windows) or has gone away. Callers skip such files by hand
    rather than crash the whole uninstall halfway through."""
    try:
        with open(path, encoding="utf-8", newline="") as fh:
            return fh.read()
    except (OSError, UnicodeDecodeError):
        return None


def edit_config(path, apply):
    """Remove the semantic-memory entries from one config file; print the diff."""
    if not os.path.isfile(path):
        print("  skip %s: no such file" % path)
        return
    text = read_utf8(path)
    if text is None:
        print("  skip %s: not readable as UTF-8; edit it by hand" % path)
        return
    if bare not in text:
        print("  skip %s: no %s entry" % (path, bare))
        return
    new = strip_plugins(text)
    while True:
        if find_key(new) is None:
            break
        stripped = strip_entry(new)
        if stripped is None or stripped == new:
            print("  skip %s: the %s entry is not a plain object, string or "
                  "array element; edit it by hand" % (path, bare))
            new = text
            break
        new = stripped
    if new == text:
        return
    if not balanced(new):
        print("  skip %s: refusing to write, the result is not balanced" % path)
        return
    print("  config %s" % path)
    for line in difflib.unified_diff(text.splitlines(True), new.splitlines(True),
                                     fromfile=path + ".before", tofile=path + ".after"):
        print("    " + line.rstrip())
    if apply:
        backup = path + ".uninstall-backup"
        if not os.path.exists(backup):
            with open(backup, "w", encoding="utf-8", newline="") as fh:
                fh.write(text)
        with open(path, "w", encoding="utf-8", newline="") as fh:
            fh.write(new)
        print("    wrote %s (backup %s)" % (path, backup))


# ---------------------------------------------------------------- main

def resolve_flags(args):
    """(apply, purge, remove_memory) after flag precedence.

    --keep-memory wins over --purge and --remove-memory, same as uninstall.sh.
    """
    apply = args.apply and not args.dry_run
    purge = args.purge
    remove_memory = args.remove_memory
    if args.keep_memory:
        remove_memory = False
        purge = False
    return apply, purge, remove_memory


def build_parser():
    ap = argparse.ArgumentParser(
        add_help=True,
        description="Uninstall semantic-memory: config entries, plugin copies, "
                    "pip package, and produced data. Dry run by default; "
                    "--apply performs the removals.")
    ap.add_argument("--apply", action="store_true", help="perform the removals")
    ap.add_argument("--dry-run", action="store_true", help="show the plan (default)")
    ap.add_argument("--purge", action="store_true",
                    help="also .venv/, .models/, and memory/")
    ap.add_argument("--remove-memory", action="store_true",
                    help="also memory/ (backed up to a tar.gz first)")
    ap.add_argument("--keep-memory", action="store_true",
                    help="never touch memory/ (also disables --purge)")
    ap.add_argument("--keep-config", action="store_true")
    ap.add_argument("--keep-plugin", action="store_true")
    ap.add_argument("--keep-python", action="store_true")
    ap.add_argument("--keep-indexes", action="store_true")
    ap.add_argument("--keep-models", action="store_true")
    ap.add_argument("--global", dest="global_config", action="store_true",
                    help="also edit ~/.config/opencode/opencode.json(c)")
    ap.add_argument("--no-kill", action="store_true",
                    help="leave the MCP server and bridge processes running")
    ap.add_argument("--no-backup", action="store_true",
                    help="delete memory/ without the tar.gz backup")
    ap.add_argument("--config", action="append", default=[], metavar="PATH",
                    help="extra opencode config file to clean (repeatable)")
    return ap


def backup_memory(memory_dir, dest):
    """Archive memory_dir into the gzip tarball at dest: the safety net before
    memory/ is deleted, pure stdlib so no external tar is needed."""
    with tarfile.open(dest, "w:gz") as tar:
        tar.add(memory_dir, arcname="memory")


def main(argv=None):
    args = build_parser().parse_args(argv)
    apply, purge, remove_memory = resolve_flags(args)
    plan = Plan(apply)
    python = pick_python()

    mode = "apply" if apply else "dry run"
    print("semantic-memory uninstall (%s) from %s" % (mode, ROOT))

    if not args.no_kill:
        pids = server_pids()
        if pids:
            plan.run("stop processes: %s" % " ".join(str(p) for p, _ in pids),
                     lambda: kill_pids(pids))
        else:
            print("  skip no %s processes running" % NAME)

    if args.keep_plugin:
        print("  skip plugin copies (--keep-plugin)")
    else:
        copies = find_plugin_copies()
        if not copies:
            print("  skip no plugin copies found")
        for copy in copies:
            remove_plugin_copy(plan, copy)

    if args.keep_config:
        print("  skip config entries (--keep-config)")
    else:
        configs = []
        if args.global_config:
            for path in config_variants(GLOBAL_CONFIG):
                if os.path.isfile(path):
                    configs.append(path)
        else:
            for path in config_variants(GLOBAL_CONFIG):
                note_text = read_utf8(path)
                if note_text is not None and bare in note_text:
                    print("  note the global config lists %s too; "
                          "add --global to remove it" % NAME)
                    break  # both names may exist; one note is enough
        for path in config_variants(REPO_CONFIG):
            if os.path.isfile(path):
                configs.append(path)
        configs.extend(args.config)
        if not configs:
            print("  skip no config files to inspect")
        for path in configs:
            edit_config(path, apply)

    if args.keep_python:
        print("  skip pip package (--keep-python)")
    else:
        show = subprocess.run([python, "-m", "pip", "show", NAME],
                              capture_output=True, timeout=60)
        if show.returncode == 0:
            plan.run("pip uninstall %s (%s)" % (NAME, python),
                     lambda: subprocess.run([python, "-m", "pip", "uninstall",
                                             "-y", NAME], check=False))
        else:
            print("  skip %s is not installed in %s" % (NAME, python))

    if args.keep_indexes:
        print("  skip index databases (--keep-indexes)")
    elif os.path.isdir(INDEX_CACHE):
        # Indexes are disposable: remove the whole cache directory, not just
        # this project.
        plan.run("delete cached index data %s" % INDEX_CACHE,
                 lambda: shutil.rmtree(INDEX_CACHE, ignore_errors=True))
    else:
        print("  skip no cached index data")

    if args.keep_models:
        print("  skip embedding model (--keep-models)")
    elif purge and os.path.isdir(os.path.join(ROOT, ".models")):
        plan.run("delete downloaded model cache %s" % os.path.join(ROOT, ".models"),
                 lambda: shutil.rmtree(os.path.join(ROOT, ".models"),
                                       ignore_errors=True))

    memory_dir = os.path.join(ROOT, "memory")
    if args.keep_memory or not (remove_memory or purge):
        print("  keep memory/*.md (add --remove-memory or --purge to delete)")
    elif not os.path.isdir(memory_dir):
        print("  skip no memory directory")
    elif args.no_backup:
        plan.run("delete %s (no backup)" % memory_dir,
                 lambda: shutil.rmtree(memory_dir, ignore_errors=True))
    else:
        dest = os.path.join(tempfile.gettempdir(),
                            "semantic-memory-memory-%s.tar.gz"
                            % time.strftime("%Y%m%d-%H%M%S"))

        def backup_and_delete():
            backup_memory(memory_dir, dest)
            shutil.rmtree(memory_dir, ignore_errors=True)
            print("    saved %s" % dest)

        plan.run("back up then delete %s" % memory_dir, backup_and_delete)

    venv_dir = os.path.join(ROOT, ".venv")
    if purge and os.path.isdir(venv_dir):
        if IS_WIN and running_inside(venv_dir):
            # Windows locks running executables: removing the venv this
            # interpreter runs from would leave a partial tree behind.
            print("  skip deleting %s: this interpreter runs from it; "
                  "rerun with the system Python to remove the venv" % venv_dir)
        else:
            plan.run("delete the venv %s" % venv_dir,
                     lambda: shutil.rmtree(venv_dir, ignore_errors=True))

    print()
    if apply:
        left = server_pids()
        print("remaining processes: %s" % (" ".join(str(p) for p, _ in left)
                                           if left else "none"))
        print("restart OpenCode and check: opencode mcp list")
    else:
        print("nothing changed; rerun with --apply")
    return 0


if __name__ == "__main__":
    sys.exit(main())