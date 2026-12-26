"""How much a recursive ``grep`` in a job command would read, found before
the job starts.

Reported 2026-12-24: agents moved ``grep -r`` over trees of 140 GB to
2.4 TB into ``job_start`` to get past the shell tool's 300 s ceiling.  Each
got the default 6 h cap, up to 14 ran at once, and 33 were killed at the
cap, where the commands after the grep (``| wc -l``) never ran.  Three
scanned the whole project through ``.ziya/<name>``, a symlink to the
project root that read like a small subdirectory.  Nothing told the caller
the size of what it had named.

``assess`` finds the recursive greps in a command, resolves their targets
(following ``cd`` and symlinks) and walks them for at most ``BUDGET_S``,
honouring ``--include``, ``--exclude`` and ``--exclude-dir``.  The walk
stops as soon as the limit is passed, so the cost is bounded whatever the
tree.  ``refusal`` is the text ``job_start`` refuses with when the scan is
over the limit and the caller named no ``max_runtime_s``; ``hints`` are
advisory lines for a scan that is admitted.

Only ``grep -r`` is judged.  ``rg`` is not: it skips ignored and binary
files and reads in parallel, so file sizes say little about its cost.
Nothing here raises into its caller, and an unparsed command is not judged.
"""
from __future__ import annotations

import fnmatch
import glob
import os
import re
import shlex
import shutil
import time
from typing import Any, Dict, List, Optional, Tuple

DEFAULT_LIMIT_GB = 20.0
LIMIT_ENV = "ZIYA_JOBS_SCAN_MAX_GB"
BUDGET_S = 2.0
MAX_GLOB_TARGETS = 200

_GREPS = {"grep", "egrep", "fgrep", "rgrep"}
_OPERATORS = {";", "&&", "||", "|", "&", "(", ")", "|&", ";;"}
_KEYWORDS = {"do", "then", "else", "elif", "{", "!", "time", "nice", "command", "exec"}
_ASSIGN = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*=")
# Short options that take a value (BSD and GNU grep).
_SHORT_VALUE = set("efABCmdD")
_LONG_VALUE = {"--include", "--exclude", "--exclude-dir", "--include-dir", "--file", "--regexp",
               "--max-count", "--context", "--after-context", "--before-context", "--label",
               "--binary-files", "--devices", "--directories", "--color", "--colour"}
# ``.{0,200}`` around a match: with -o BSD grep measured 0.85 MB/s on it.
_CONTEXT_REPEAT = re.compile(r"\.\\?\{\d*,\d+\\?\}")


def limit_bytes() -> int:
    """Bytes a recursive grep may be about to read before ``job_start`` asks
    for an explicit ``max_runtime_s``.  ``ZIYA_JOBS_SCAN_MAX_GB`` replaces
    the default; 0 turns the check off."""
    raw = (os.environ.get(LIMIT_ENV) or "").strip()
    gb = DEFAULT_LIMIT_GB
    if raw:
        try:
            gb = float(raw)
        except ValueError:
            gb = DEFAULT_LIMIT_GB
    return int(max(0.0, gb) * (1 << 30))


def _tokens(command: str) -> List[str]:
    lex = shlex.shlex(command, posix=True, punctuation_chars=True)
    lex.whitespace_split = True
    return list(lex)


def _parse_grep(args: List[str]) -> Optional[Dict[str, Any]]:
    """Options and targets of one grep invocation; None when not recursive."""
    recursive = False
    pattern_given = False
    flags: set = set()
    includes: List[str] = []
    excludes: List[str] = []
    exclude_dirs: List[str] = []
    patterns: List[str] = []
    pattern_files: List[str] = []
    positional: List[str] = []
    i = 0
    opts_done = False
    while i < len(args):
        a = args[i]
        i += 1
        if opts_done or not a.startswith("-") or a == "-":
            positional.append(a)
            continue
        if a == "--":
            opts_done = True
            continue
        if a.startswith("--"):
            name, eq, val = a.partition("=")
            if not eq and name in _LONG_VALUE and i < len(args):
                val = args[i]
                i += 1
            if name in ("--recursive", "--dereference-recursive"):
                recursive = True
            elif name == "--include":
                includes.append(val)
            elif name == "--exclude":
                excludes.append(val)
            elif name == "--exclude-dir":
                exclude_dirs.append(val)
            elif name == "--regexp":
                pattern_given = True
                patterns.append(val)
            elif name == "--file":
                pattern_given = True
                pattern_files.append(val)
            elif name == "--only-matching":
                flags.add("o")
            continue
        cluster = a[1:]
        j = 0
        while j < len(cluster):
            ch = cluster[j]
            j += 1
            if ch in "rR":
                recursive = True
            if ch in _SHORT_VALUE:
                val = cluster[j:]
                if not val and i < len(args):
                    val = args[i]
                    i += 1
                if ch == "e":
                    pattern_given = True
                    patterns.append(val)
                elif ch == "f":
                    pattern_given = True
                    pattern_files.append(val)
                break
            flags.add(ch)
    if not pattern_given and positional:
        patterns.append(positional.pop(0))
    if not recursive:
        return None
    return {"targets": positional or ["."], "flags": flags, "includes": includes,
            "excludes": excludes, "exclude_dirs": [d.rstrip("/") for d in exclude_dirs],
            "patterns": patterns, "pattern_files": pattern_files}


def find_scans(command: str, cwd: str) -> List[Dict[str, Any]]:
    """The recursive greps of ``command``, each with the directory it runs in."""
    toks = _tokens(command)
    out: List[Dict[str, Any]] = []
    here = cwd
    i = 0
    at_command = True
    while i < len(toks):
        t = toks[i]
        if t in _OPERATORS:
            at_command = True
            i += 1
            continue
        if not at_command:
            i += 1
            continue
        if t in _KEYWORDS or _ASSIGN.match(t):
            i += 1
            continue
        at_command = False
        # The words of this simple command, without its redirections.
        j = i + 1
        words: List[str] = []
        while j < len(toks) and toks[j] not in _OPERATORS:
            w = toks[j]
            if w and set(w) <= set("<>&") and (">" in w or "<" in w):
                j += 2                          # the operator and its file
                continue
            if w.isdigit() and j + 1 < len(toks) and toks[j + 1][:1] in ("<", ">"):
                j += 1                          # the descriptor of ``2>``
                continue
            words.append(w)
            j += 1
        name = os.path.basename(t)
        if name == "cd" and words and "$" not in words[0] and "`" not in words[0]:
            here = os.path.normpath(os.path.join(here, os.path.expanduser(words[0])))
        elif name in _GREPS:
            parsed = _parse_grep((["-r"] if name == "rgrep" else []) + words)
            if parsed:
                parsed["cwd"] = here
                out.append(parsed)
        i = j
    return out


def _walk(root: str, scan: Dict[str, Any], limit: int, deadline: float,
          seen: set) -> Tuple[int, int, bool]:
    """``(bytes, files, complete)`` of what grep would read under ``root``.
    Symbolic links below the root are not followed, as ``grep -r`` does not."""
    inc, exc, exd = scan["includes"], scan["excludes"], scan["exclude_dirs"]
    total = files = 0

    def wanted(name: str) -> bool:
        if inc and not any(fnmatch.fnmatch(name, g) for g in inc):
            return False
        return not any(fnmatch.fnmatch(name, g) for g in exc)

    if os.path.isfile(root):
        try:
            return (os.path.getsize(root), 1, True) if root not in seen else (0, 0, True)
        except OSError:
            return 0, 0, True
        finally:
            seen.add(root)
    stack = [root]
    while stack:
        d = stack.pop()
        if d in seen:
            continue
        seen.add(d)
        try:
            with os.scandir(d) as it:
                for e in it:
                    try:
                        if e.is_dir(follow_symlinks=False):
                            if not any(fnmatch.fnmatch(e.name, g) for g in exd):
                                stack.append(e.path)
                        elif e.is_file(follow_symlinks=False) and wanted(e.name):
                            total += e.stat(follow_symlinks=False).st_size
                            files += 1
                    except OSError:
                        continue
        except OSError:
            continue
        if total >= limit or time.monotonic() > deadline:
            return total, files, False
    return total, files, True


def assess(command: str, cwd: Optional[str], project_root: str,
           budget_s: float = BUDGET_S) -> Optional[Dict[str, Any]]:
    """What the recursive greps of ``command`` would read, or None when it
    has none (or could not be parsed)."""
    try:
        return _assess(command, cwd, project_root, budget_s)
    except Exception:  # noqa: BLE001 -- a pre-check never breaks job_start
        return None


def _assess(command: str, cwd: Optional[str], project_root: str,
            budget_s: float) -> Optional[Dict[str, Any]]:
    limit = limit_bytes()
    if not limit or "grep" not in (command or ""):
        return None
    root = os.path.realpath(project_root)
    start = os.path.realpath(os.path.join(root, cwd)) if cwd else root
    scans = find_scans(command, start)
    if not scans:
        return None
    deadline = time.monotonic() + budget_s
    seen: set = set()
    total = files = 0
    complete = True
    targets: List[Dict[str, Any]] = []
    notes: List[str] = []
    for scan in scans:
        for arg in scan["targets"]:
            if "$" in arg or "`" in arg:
                continue                        # a shell variable: unknown here
            path = os.path.join(scan["cwd"], os.path.expanduser(arg))
            paths = (glob.glob(path)[:MAX_GLOB_TARGETS] if glob.has_magic(path) else [path])
            for p in paths:
                real = os.path.realpath(p)
                if not os.path.exists(real):
                    continue
                b, n, done = _walk(real, scan, max(1, limit - total), deadline, seen)
                total += b
                files += n
                complete = complete and done
                t: Dict[str, Any] = {"target": arg, "resolves_to": real, "bytes": b, "files": n}
                if real == root or root.startswith(real.rstrip(os.sep) + os.sep):
                    t["whole_project"] = True
                if os.path.normpath(p) != real:
                    t["via_symlink"] = True
                targets.append(t)
        pats = scan["patterns"]
        if "o" in scan["flags"] and any(_CONTEXT_REPEAT.search(p or "") for p in pats):
            notes.append("-o with .{0,N} around the match is the slowest form of grep (under "
                         "1 MB/s measured): list the matching files with -l and a literal first, "
                         "then cut the context out of those files")
        if scan["pattern_files"]:
            notes.append("-f with a pattern file slows as patterns are added; one pass of rg "
                         "-F -f, or of a Python script holding the patterns in a set, reads "
                         "the tree once")
    if not targets:
        return None
    return {"bytes": total, "files": files, "complete": complete, "limit_bytes": limit,
            "over_limit": total >= limit, "targets": targets, "notes": list(dict.fromkeys(notes)),
            "rg_available": shutil.which("rg") is not None}


def _gb(n: int) -> str:
    return f"{n / (1 << 30):.1f} GB"


def _target_lines(a: Dict[str, Any]) -> List[str]:
    lines = []
    for t in a["targets"][:8]:
        extra = ""
        if t.get("whole_project"):
            extra = " (the whole project root" + (", reached through a symbolic link)"
                                                   if t.get("via_symlink") else ")")
        elif t.get("via_symlink"):
            extra = " (through a symbolic link)"
        lines.append(f"  - {t['target']} -> {t['resolves_to']}{extra}: "
                     f"{'at least ' if not a['complete'] else ''}{_gb(t['bytes'])} in "
                     f"{t['files']:,} files")
    return lines


def _advice(a: Dict[str, Any]) -> List[str]:
    out = []
    try:
        from app.utils import search_service
        if search_service.tool_registered():
            out.append("Use the file_search tool instead of a grep job: it runs a faster engine, "
                       "takes all the patterns in one pass (patterns=[...], by_pattern=true) and "
                       "is limited in how many run at once.")
    except Exception:  # noqa: BLE001 -- advice only
        pass
    out.append("Narrow it: name the subdirectories that hold what you are looking for, restrict "
               "file types with --include='*.md' (and the like), and leave raw data out with "
               "--exclude-dir / --exclude.")
    if a.get("rg_available"):
        out.append("Prefer rg (ripgrep, on PATH): it reads in parallel, skips binary and "
                   "ignored files, and takes -F -f pattern lists in one pass.")
    out += a.get("notes") or []
    return out


def refusal(a: Optional[Dict[str, Any]], max_runtime_s: Any) -> Optional[str]:
    """Why ``job_start`` refuses this command, or None when it is admitted:
    a scan over the limit needs a ``max_runtime_s`` the caller chose."""
    if not a or not a.get("over_limit") or max_runtime_s:
        return None
    return "\n".join(
        ["This command runs a recursive grep over more than "
         f"{_gb(a['limit_bytes'])} (counting stopped there):"]
        + _target_lines(a)
        + ["Nothing was started. grep reads every byte of that, on one core, and a job "
           "killed at its runtime cap never runs the commands after the grep."]
        + _advice(a)
        + ["To run it as written, pass max_runtime_s set to how long you will actually wait "
           "for the result, and job_kill it if you stop waiting. "
           f"({LIMIT_ENV} sets this limit; 0 turns the check off.)"])


def hints(a: Optional[Dict[str, Any]]) -> List[str]:
    """Advisory lines for an admitted job; [] when there is nothing to say."""
    if not a:
        return []
    out: List[str] = []
    whole = [t for t in a["targets"] if t.get("whole_project")]
    if a.get("over_limit"):
        out.append(f"recursive grep over more than {_gb(a['limit_bytes'])}; admitted because "
                   "max_runtime_s was given. job_kill it if you stop waiting.")
    elif whole:
        t = whole[0]
        out.append(f"{t['target']} resolves to {t['resolves_to']}, the whole project root"
                   + (" (through a symbolic link)" if t.get("via_symlink") else "") + ".")
    if out or a.get("notes"):
        out += a.get("notes") or []
    return out
