"""File content search as a service (design/file-search.md).

The ``file_search`` tool calls ``search`` instead of the model writing
``grep -r`` into the shell or a job.  Reported 2026-12-24: agents ran
1,570 recursive BSD greps over trees of up to 2.4 TB, up to 14 at once, at
1 to 35 MB/s each.  What a shell grep cannot give, and this does:

* **A fast engine behind one interface.**  ripgrep when it is installed
  (on PATH or beside this interpreter, where the ``ripgrep`` wheel puts
  it); otherwise Python ``re`` over each file, which measured 13 times
  faster than ``grep -E`` on an alternation.  The caller does not choose.
* **One walk, with one meaning for globs.**  The service walks the tree
  itself (symbolic links are not followed, ``.git`` is skipped) and hands
  the engine files, so ``include`` / ``exclude`` mean the same under both
  engines and the bytes read are known.
* **Bounded.**  At most ``ZIYA_SEARCH_MAX_CONCURRENT`` searches (default 2)
  run at once on this server and the rest wait their turn; each has a
  time limit and returns what it found, marked incomplete, when it ends.
  ripgrep runs under ``nice``.
* **No repeats.**  A search identical to one already running waits for
  that one's result.  Many patterns go in one pass (``by_pattern`` says
  which matched where), so nothing loops over keys.
* **Structured, capped results.**  Lines are cut to a window around the
  match.  Past ``max_results`` the full list goes to a JSONL file under
  ``.ziya/search/`` that ``analyze`` reads.

* **Unchanged directories are not read twice.**  A completed search
  keeps, per directory, a digest of its files (name, size, modification
  and change time, inode) and what matched in each.  The same search
  again reads only the directories whose digest differs and reuses the
  rest, so parallel lanes that repeat a scan pay for the walk alone.
  Nothing is compared by clock.  ``fresh=true`` reads everything.

The walk runs on its own thread and hands batches to the engine through a
queue, so listing directories and reading files overlap.

``search`` blocks; ``search_async`` runs it on the service's own pool.
"""
from __future__ import annotations

import asyncio
import base64
import contextvars
import functools
import hashlib
import json
import mmap
import os
import queue
import re
import secrets
import shutil
import struct
import subprocess
import sys
import tempfile
import threading
import time
from collections import OrderedDict
from concurrent.futures import ThreadPoolExecutor
from typing import Any, Callable, Dict, Iterator, List, Optional, Tuple

from app.utils.logging_utils import logger

MODES = ("files", "matches", "count")
DEFAULT_TIMEOUT_S = 60.0
MAX_TIMEOUT_S = 900.0
DEFAULT_MAX_RESULTS = 200
MAX_RESULTS = 2000
MAX_PATTERNS = 500
MAX_PATTERN_CHARS = 100_000          # all patterns together
MAX_GLOBS = 64
LINE_BYTES = 240                     # a match line is cut to about this much
SPILL_MAX_ROWS = 1_000_000
SPILL_KEEP_S = 7 * 86_400
DEFAULT_SLOTS = 2
SLOTS_ENV = "ZIYA_SEARCH_MAX_CONCURRENT"
ENGINE_ENV = "ZIYA_SEARCH_ENGINE"    # rg | python; unset = rg when found
BATCH_FILES = 1000
BATCH_ARG_BYTES = 120_000
BATCH_DATA_BYTES = 2 << 30
BINARY_SNIFF = 8192
READ_WHOLE_MAX = 64 << 20            # larger files are mapped, not read
PER_FILE_LINES = 20_000
POOL_WORKERS = 16
QUEUE_BATCHES = 8                    # batches the walk may be ahead of the engine
CACHE_KEYS = 16                      # searches whose per-directory results are kept
CACHE_MAX_DIRS = 300_000
CACHE_MAX_ROWS = 200_000

_pool = ThreadPoolExecutor(max_workers=POOL_WORKERS, thread_name_prefix="ziya-search")
_lock = threading.Lock()
_slots_sem: Optional[threading.BoundedSemaphore] = None
_slots_n = 0
_running = 0
_flights: Dict[str, "_Flight"] = {}
_cache: "OrderedDict[str, _Entry]" = OrderedDict()


class SearchError(Exception):
    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code


class _Flight:
    def __init__(self) -> None:
        self.done = threading.Event()
        self.result: Optional[Dict[str, Any]] = None
        self.error: Optional[SearchError] = None


class _Entry:
    """What a completed search found: each directory's digest and each
    matching file's result."""

    def __init__(self, dirs: Dict[str, bytes], hits: Dict[str, list]):
        self.dirs = dirs
        self.hits = hits


# --------------------------------------------------------------------------- #
# Engine and limits
# --------------------------------------------------------------------------- #

def find_rg() -> Optional[str]:
    """ripgrep's path: on PATH, or beside this interpreter (the ``ripgrep``
    wheel installs it there, and a job's PATH may not include that)."""
    found = shutil.which("rg")
    if found:
        return found
    name = "rg.exe" if sys.platform == "win32" else "rg"
    for d in {os.path.dirname(sys.executable), os.path.join(sys.prefix, "bin"),
              os.path.join(sys.prefix, "Scripts")}:
        cand = os.path.join(d, name)
        if os.path.isfile(cand) and os.access(cand, os.X_OK):
            return cand
    return None


def engine_name(engine: Optional[str] = None) -> Tuple[str, Optional[str]]:
    """``(name, rg path)`` of the engine a search would use now."""
    want = (engine or os.environ.get(ENGINE_ENV) or "").strip().lower()
    if want == "python":
        return "python", None
    rg = find_rg()
    if rg:
        return "rg", rg
    if want == "rg":
        raise SearchError("no_engine", "ripgrep was asked for and is not installed.")
    return "python", None


def slots() -> int:
    raw = (os.environ.get(SLOTS_ENV) or "").strip()
    try:
        n = int(raw) if raw else DEFAULT_SLOTS
    except ValueError:
        n = DEFAULT_SLOTS
    return max(1, min(n, POOL_WORKERS))


def _semaphore() -> threading.BoundedSemaphore:
    global _slots_sem, _slots_n
    with _lock:
        n = slots()
        if _slots_sem is None or (n != _slots_n and _running == 0):
            _slots_sem, _slots_n = threading.BoundedSemaphore(n), n
        return _slots_sem


def tool_registered() -> bool:
    """Whether the ``file_search`` tool is offered by this server, so prompt
    text and refusals name it only when a model can call it."""
    try:
        from app.mcp.builtin_tools import get_builtin_tools_for_category, is_builtin_category_enabled
        if not is_builtin_category_enabled("fileio"):
            return False
        return any(getattr(t, "name", None) == "file_search"
                   for t in get_builtin_tools_for_category("fileio"))
    except Exception:  # noqa: BLE001 -- unknown is "not offered"
        return False


# --------------------------------------------------------------------------- #
# Globs and the walk
# --------------------------------------------------------------------------- #

def glob_regex(glob: str) -> Tuple["re.Pattern[str]", bool]:
    """``(regex over a path relative to the search root, directories only)``.

    The rules of a .gitignore line: a glob with no ``/`` (other than a
    trailing one) matches a name at any depth; one with a ``/`` is anchored
    at the search root; a trailing ``/`` matches directories only; ``*``
    stays inside one path component and ``**`` crosses them.
    """
    g = glob.strip()
    dir_only = g.endswith("/")
    g = g.rstrip("/")
    anchored = "/" in g
    g = g.lstrip("/")
    out: List[str] = []
    i = 0
    while i < len(g):
        c = g[i]
        if g.startswith("**/", i):
            out.append("(?:.*/)?")
            i += 3
        elif g.startswith("**", i):
            out.append(".*")
            i += 2
        elif c == "*":
            out.append("[^/]*")
            i += 1
        elif c == "?":
            out.append("[^/]")
            i += 1
        elif c == "[" and g.find("]", i + 1) != -1:
            j = g.find("]", i + 1)
            body = g[i + 1:j]
            if body.startswith("!"):
                body = "^" + body[1:]
            out.append("[" + body.replace("\\", "\\\\") + "]")
            i = j + 1
        else:
            out.append(re.escape(c))
            i += 1
    return re.compile(("" if anchored else "(?:.*/)?") + "".join(out) + r"\Z"), dir_only


def walk_dirs(base: str, include: List[str], exclude: List[str], stop: Callable[[], Any]
              ) -> Iterator[Tuple[str, List[Tuple[str, int]], Optional[bytes]]]:
    """``(directory relative to base, [(path, size)], digest)`` for each
    directory under ``base`` with files the globs keep.

    A file is covered by a glob that matches it or a directory above it.
    Symbolic links are not followed and ``.git`` is not entered.  The
    digest covers the kept files' names, sizes, modification and change
    times and inode numbers: equal digests mean nothing in the directory
    was written, replaced, added or removed.  It is None for a single file.
    """
    inc = [glob_regex(g) for g in include]
    exc = [glob_regex(g) for g in exclude]
    if os.path.isfile(base):
        try:
            yield "", [(base, os.path.getsize(base))], None
        except OSError:
            pass
        return
    stack: List[Tuple[str, str, bool]] = [(base, "", not inc)]
    while stack:
        if stop():
            return
        d, rel_d, covered = stack.pop()
        try:
            with os.scandir(d) as it:
                entries = sorted(it, key=lambda e: e.name)
        except OSError:
            continue
        subdirs: List[Tuple[str, str, bool]] = []
        files: List[Tuple[str, int]] = []
        h = hashlib.blake2b(digest_size=16)
        for e in entries:
            rel = f"{rel_d}/{e.name}" if rel_d else e.name
            try:
                if e.is_dir(follow_symlinks=False):
                    if e.name == ".git" or any(rx.match(rel) for rx, _d in exc):
                        continue
                    subdirs.append((e.path, rel, covered or any(rx.match(rel) for rx, _d in inc)))
                elif e.is_file(follow_symlinks=False):
                    if any(rx.match(rel) for rx, dir_only in exc if not dir_only):
                        continue
                    if covered or any(rx.match(rel) for rx, dir_only in inc if not dir_only):
                        st = e.stat(follow_symlinks=False)
                        files.append((e.path, st.st_size))
                        h.update(e.name.encode("utf-8", "surrogateescape") + b"\0")
                        h.update(struct.pack("<qqqQ", st.st_size, st.st_mtime_ns, st.st_ctime_ns,
                                             st.st_ino & 0xFFFFFFFFFFFFFFFF))
            except OSError:
                continue
        if files:
            yield rel_d, files, h.digest()
        stack.extend(reversed(subdirs))


def walk(base: str, include: List[str], exclude: List[str],
         stop: Callable[[], Any]) -> Iterator[Tuple[str, int]]:
    """``(path, size)`` of each regular file ``walk_dirs`` keeps."""
    for _rel, files, _digest in walk_dirs(base, include, exclude, stop):
        yield from files


# --------------------------------------------------------------------------- #
# The request
# --------------------------------------------------------------------------- #

def _str_list(v: Any, what: str, limit: int) -> List[str]:
    if v is None:
        return []
    if isinstance(v, str):
        v = [v]
    if not isinstance(v, (list, tuple)) or any(not isinstance(x, str) for x in v):
        raise SearchError("bad_request", f"{what} must be a list of strings.")
    out = list(dict.fromkeys(x for x in v if x.strip()))
    if len(out) > limit:
        raise SearchError("bad_request", f"{what}: at most {limit} entries.")
    return out


def build_request(project_root: str, *, pattern: Any = None, patterns: Any = None,
                  path: Optional[str] = None, fixed: bool = False, ignore_case: bool = False,
                  include: Any = None, exclude: Any = None, mode: str = "files",
                  by_pattern: bool = False, max_results: Any = None, timeout_s: Any = None,
                  max_file_mb: Any = None, fresh: bool = False) -> Dict[str, Any]:
    """Validate the arguments of one search.  Raises ``SearchError``."""
    pats = _str_list(patterns, "patterns", MAX_PATTERNS)
    if isinstance(pattern, str) and pattern:
        pats = list(dict.fromkeys([pattern] + pats))
    if not pats:
        raise SearchError("bad_request", "Give pattern, or patterns (a list), to search for.")
    if len(pats) > MAX_PATTERNS or sum(len(p) for p in pats) > MAX_PATTERN_CHARS:
        raise SearchError("bad_request", f"At most {MAX_PATTERNS} patterns of "
                                         f"{MAX_PATTERN_CHARS:,} characters together.")
    if any("\n" in p or "\0" in p for p in pats):
        raise SearchError("bad_request", "A pattern cannot contain a line break: the search is "
                                         "line by line. Give each line as its own pattern.")
    if mode not in MODES:
        raise SearchError("bad_request", f"mode must be one of {', '.join(MODES)}.")
    if by_pattern and not fixed:
        raise SearchError("bad_request", "by_pattern needs fixed=true: a match is assigned to "
                                         "the literal pattern it equals.")
    root = os.path.realpath(project_root)
    raw = path or "."
    target = os.path.realpath(raw if os.path.isabs(raw) else os.path.join(root, raw))
    if not os.path.exists(target):
        raise SearchError("not_found", f"No such file or directory: {raw}")
    try:
        cap = int(max_results) if max_results is not None else DEFAULT_MAX_RESULTS
        limit = float(timeout_s) if timeout_s else DEFAULT_TIMEOUT_S
        big = float(max_file_mb) if max_file_mb else 0.0
    except (TypeError, ValueError):
        raise SearchError("bad_request", "max_results, timeout_s and max_file_mb are numbers.") from None
    return {
        "root": root, "target": target, "path": raw, "patterns": pats, "fixed": bool(fixed),
        "ignore_case": bool(ignore_case), "include": _str_list(include, "include", MAX_GLOBS),
        "exclude": _str_list(exclude, "exclude", MAX_GLOBS), "mode": mode,
        "by_pattern": bool(by_pattern), "max_results": max(1, min(cap, MAX_RESULTS)),
        "timeout_s": max(1.0, min(limit, MAX_TIMEOUT_S)),
        "max_file_bytes": int(max(0.0, big) * (1 << 20)), "fresh": bool(fresh),
        # Whether the engine must report every match (not one answer per file).
        "stream": mode == "matches" or bool(by_pattern),
    }


def _flight_key(req: Dict[str, Any]) -> str:
    return json.dumps({k: v for k, v in req.items() if k not in ("timeout_s", "path", "fresh")},
                      sort_keys=True)


def _fold(req: Dict[str, Any], text: str) -> str:
    return text.lower() if req["ignore_case"] else text


def _clip(line: bytes, start: int, end: int) -> str:
    """The part of ``line`` around ``[start, end)``, about LINE_BYTES long."""
    line = line.rstrip(b"\r\n")
    if len(line) <= LINE_BYTES:
        return line.decode("utf-8", "replace")
    side = max(20, (LINE_BYTES - min(end - start, LINE_BYTES // 2)) // 2)
    a, b = max(0, start - side), min(len(line), end + side)
    return (("…" if a else "") + line[a:b].decode("utf-8", "replace")
            + ("…" if b < len(line) else ""))


# --------------------------------------------------------------------------- #
# Collecting results
# --------------------------------------------------------------------------- #

class _Collector:
    """What a search has found so far, and whether it must stop."""

    def __init__(self, req: Dict[str, Any], deadline: float,
                 cancelled: Optional[Callable[[], bool]]):
        self.req = req
        self.deadline = deadline
        self.cancelled = cancelled
        self.stop_reason: Optional[str] = None
        self.files: Dict[str, int] = {}          # path -> matches (0 when not counted)
        self.file_patterns: Dict[str, set] = {}  # path -> patterns found (by_pattern)
        self.pattern_matches: Dict[str, int] = {}
        self.pattern_of = {_fold(req, p): p for p in req["patterns"]}
        self.rows: List[Dict[str, Any]] = []     # matches mode: the first max_results
        self.n_lines = 0
        self.n_matches = 0
        self.files_searched = 0
        self.bytes_searched = 0
        self.reused_files = 0
        self.reused_bytes = 0
        self.large: List[Tuple[int, str]] = []
        self.n_large = 0
        # For the next identical search: every directory's digest and every
        # matching file's result.  None once there is too much to keep.
        self.dirs: Optional[Dict[str, bytes]] = {}
        self.record: Optional[Dict[str, list]] = {}
        self._record_rows = 0
        self.notes: List[str] = []
        self._spill = None
        self._spill_tmp: Optional[str] = None

    # -- stopping -----------------------------------------------------------
    def check(self) -> Optional[str]:
        if self.stop_reason is None:
            if self.cancelled is not None and self.cancelled():
                self.stop_reason = "user_message"
            elif time.monotonic() > self.deadline:
                self.stop_reason = "timeout"
        return self.stop_reason

    # -- input from the walk --------------------------------------------------
    def rel(self, path: str) -> str:
        root = self.req["root"]
        if path == root:
            return "."
        return path[len(root) + 1:] if path.startswith(root + os.sep) else path

    def skip_large(self, path: str, size: int) -> None:
        self.n_large += 1
        self.large.append((size, self.rel(path)))
        self.large.sort(reverse=True)
        del self.large[5:]

    # -- input from an engine ---------------------------------------------------
    def add(self, path: str, n_matches: int = 0, counts: Optional[Dict[str, int]] = None,
            lines: Optional[List[Tuple[int, str]]] = None) -> None:
        """A file with a match: how many (when counted), per folded match
        text (by_pattern), and its match lines (matches mode)."""
        rel = self.rel(path)
        if self.record is not None:
            self._record_rows += 1 + len(lines or ())
            if self._record_rows > CACHE_MAX_ROWS:
                self.record = None
            else:
                rec = self.record.get(path)
                if rec is None:
                    self.record[path] = [n_matches, dict(counts) if counts else None,
                                         list(lines) if lines else None]
                else:
                    rec[0] += n_matches
                    if counts:
                        rec[1] = rec[1] or {}
                        for k, v in counts.items():
                            rec[1][k] = rec[1].get(k, 0) + v
                    if lines:
                        rec[2] = (rec[2] or []) + list(lines)
        if rel in self.files or len(self.files) < SPILL_MAX_ROWS:
            self.files[rel] = self.files.get(rel, 0) + n_matches
        elif self.stop_reason is None:
            self.stop_reason = "max_rows"
        self.n_matches += n_matches
        if counts:
            found = self.file_patterns.setdefault(rel, set())
            for text, n in counts.items():
                pat = self.pattern_of.get(text)
                if pat is not None:
                    found.add(pat)
                    self.pattern_matches[pat] = self.pattern_matches.get(pat, 0) + n
        if self.req["mode"] == "matches":
            for line_no, text in lines or []:
                self._row({"path": rel, "line": line_no, "text": text})

    def _row(self, row: Dict[str, Any]) -> None:
        self.n_lines += 1
        cap = self.req["max_results"]
        if len(self.rows) < cap:
            self.rows.append(row)
            return
        if self._spill is None:
            fd, self._spill_tmp = tempfile.mkstemp(prefix="ziya-search-", suffix=".jsonl")
            self._spill = os.fdopen(fd, "w", encoding="utf-8")
            for r in self.rows:
                self._spill.write(json.dumps(r, ensure_ascii=False) + "\n")
        self._spill.write(json.dumps(row, ensure_ascii=False) + "\n")
        if self.n_lines >= SPILL_MAX_ROWS and self.stop_reason is None:
            self.stop_reason = "max_rows"

    # -- the reply ------------------------------------------------------------
    def _spill_path(self) -> Tuple[str, str]:
        d = os.path.join(self.req["root"], ".ziya", "search")
        os.makedirs(d, exist_ok=True)
        _prune(d)
        name = f"s_{secrets.token_hex(6)}.jsonl"
        return os.path.join(d, name), f".ziya/search/{name}"

    def finish(self, engine: str, started: float, queued_s: float) -> Dict[str, Any]:
        req = self.req
        mode, cap = req["mode"], req["max_results"]
        out: Dict[str, Any] = {
            "ok": True, "engine": engine, "mode": mode, "complete": self.stop_reason is None,
            "path": req["path"], "elapsed_s": round(time.monotonic() - started, 2),
            "files_matched": len(self.files),
            "searched": {"files": self.files_searched, "bytes": self.bytes_searched},
        }
        if req["target"] != os.path.normpath(os.path.join(req["root"], req["path"])):
            out["resolves_to"] = req["target"]
        if queued_s >= 0.05:
            out["queued_s"] = round(queued_s, 2)
        if self.reused_files:
            # Files in directories unchanged since the same search last ran.
            out["reused"] = {"files": self.reused_files, "bytes": self.reused_bytes}
        if mode != "files" or req["stream"]:
            out["matches"] = self.n_matches
        full: Optional[str] = None
        if mode == "matches":
            out["lines_matched"] = self.n_lines
            # ripgrep reports files in the order its threads finish them.
            out["results"] = sorted(self.rows, key=lambda r: (r["path"], r["line"]))
            if self._spill is not None:
                self._spill.close()
                dest, full = self._spill_path()
                shutil.move(self._spill_tmp, dest)
        else:
            if mode == "count":
                items = sorted(self.files.items(), key=lambda kv: (-kv[1], kv[0]))
                rows = [{"path": p, "count": n} for p, n in items]
            else:
                rows = [{"path": p} for p in sorted(self.files)]
            if req["by_pattern"]:
                for r in rows:
                    r["patterns"] = sorted(self.file_patterns.get(r["path"], ()))
            out["results"] = rows[:cap]
            if len(rows) > cap:
                dest, full = self._spill_path()
                with open(dest, "w", encoding="utf-8") as f:
                    for r in rows:
                        f.write(json.dumps(r, ensure_ascii=False) + "\n")
        if full:
            out["truncated"] = True
            out["full_results"] = full
            out["full_results_hint"] = (f"All rows are in {full} (JSONL). Read them with "
                                        f"analyze(sql=..., inputs={{'r': '{full}'}}).")
        if req["by_pattern"]:
            per: Dict[str, Dict[str, int]] = {p: {"files": 0, "matches": 0} for p in req["patterns"]}
            for found in self.file_patterns.values():
                for p in found:
                    per[p]["files"] += 1
            for p, n in self.pattern_matches.items():
                per[p]["matches"] = n
            hit = {p: v for p, v in per.items() if v["files"]}
            out["by_pattern"] = dict(sorted(hit.items(), key=lambda kv: -kv[1]["files"])[:cap])
            out["patterns_without_match"] = [p for p in req["patterns"] if p not in hit][:cap]
        if self.n_large:
            out["skipped_large"] = {"files": self.n_large,
                                    "largest": [{"path": p, "bytes": s} for s, p in self.large]}
        if self.stop_reason:
            out["reason"] = self.stop_reason
            out["message"] = _INCOMPLETE[self.stop_reason].format(t=req["timeout_s"])
        if self.notes:
            out["notes"] = list(dict.fromkeys(self.notes))
        return out

    def discard(self) -> None:
        if self._spill is not None:
            try:
                self._spill.close()
                os.unlink(self._spill_tmp)
            except OSError:
                pass


_INCOMPLETE = {
    "timeout": ("Stopped at the {t:.0f} s limit: the results cover only the files searched so "
                "far. Narrow the search (path, include, exclude, max_file_mb) rather than "
                f"repeating it; timeout_s may be raised to {MAX_TIMEOUT_S:.0f}."),
    "user_message": "Stopped because the user sent a message. The results are partial.",
    "max_rows": (f"Stopped at {SPILL_MAX_ROWS:,} result rows. Narrow the search, or use "
                 "mode='files' or 'count'."),
}


def _prune(directory: str) -> None:
    now = time.time()
    try:
        for e in os.scandir(directory):
            if e.name.startswith("s_") and now - e.stat().st_mtime > SPILL_KEEP_S:
                os.unlink(e.path)
    except OSError:
        pass


# --------------------------------------------------------------------------- #
# Engines
# --------------------------------------------------------------------------- #

def _produce(req: Dict[str, Any], col: _Collector, entry: Optional[_Entry],
             q: "queue.Queue", abort: threading.Event) -> None:
    """The walk, on its own thread: batches of files to read, large files
    skipped, and results reused for directories that have not changed."""

    def put(item: Any) -> bool:
        while not abort.is_set():
            try:
                q.put(item, timeout=0.2)
                return True
            except queue.Full:
                continue
        return False

    cap = req["max_file_bytes"]
    batch: List[Tuple[str, int]] = []
    arg_bytes = data_bytes = 0
    reused_files = reused_bytes = 0
    try:
        for rel_dir, files, digest in walk_dirs(req["target"], req["include"], req["exclude"],
                                                lambda: abort.is_set() or col.stop_reason):
            dirs = col.dirs
            if dirs is not None and digest is not None:
                if len(dirs) >= CACHE_MAX_DIRS:
                    col.dirs = None
                else:
                    dirs[rel_dir] = digest
            same = entry is not None and digest is not None and entry.dirs.get(rel_dir) == digest
            for path, size in files:
                if size == 0:
                    continue
                if cap and size > cap:
                    if not put(("large", path, size)):
                        return
                elif same:
                    reused_files += 1
                    reused_bytes += size
                    hit = entry.hits.get(path)
                    if hit is not None and not put(("hit", path, hit)):
                        return
                else:
                    batch.append((path, size))
                    arg_bytes += len(path) + 1
                    data_bytes += size
                    if (len(batch) >= BATCH_FILES or arg_bytes >= BATCH_ARG_BYTES
                            or data_bytes >= BATCH_DATA_BYTES):
                        if not put(("batch", batch)):
                            return
                        batch, arg_bytes, data_bytes = [], 0, 0
        if batch:
            put(("batch", batch))
        put(("reused", reused_files, reused_bytes))
    except Exception as e:  # noqa: BLE001 -- raised again by the consumer
        put(("error", e))
    finally:
        while True:                             # the end marker must arrive
            try:
                q.put(None, timeout=0.2)
                break
            except queue.Full:
                if abort.is_set():
                    try:
                        q.get_nowait()
                    except queue.Empty:
                        pass


def _batches(req: Dict[str, Any], col: _Collector,
             entry: Optional[_Entry]) -> Iterator[List[Tuple[str, int]]]:
    """Batches of ``(path, size)`` for an engine to read.  Everything else
    the walk reports is applied to ``col`` here, on the caller's thread."""
    q: "queue.Queue" = queue.Queue(maxsize=QUEUE_BATCHES)
    abort = threading.Event()
    walker = threading.Thread(target=_produce, args=(req, col, entry, q, abort),
                              name="ziya-search-walk", daemon=True)
    walker.start()
    try:
        while True:
            item = q.get()
            if item is None:
                return
            kind = item[0]
            if kind == "error":
                raise item[1]
            if col.check():
                continue                        # drain; the walk stops on its own
            if kind == "large":
                col.skip_large(item[1], item[2])
            elif kind == "hit":
                n, counts, lines = item[2]
                col.add(item[1], n, counts, lines)
            elif kind == "reused":
                col.reused_files, col.reused_bytes = item[1], item[2]
            else:
                col.files_searched += len(item[1])
                col.bytes_searched += sum(size for _p, size in item[1])
                yield item[1]
    finally:
        abort.set()
        walker.join(timeout=5.0)


def _rg_argv(rg: str, req: Dict[str, Any]) -> List[str]:
    # Every core, shared between the searches that may run at once.
    threads = max(2, (os.cpu_count() or 4) // slots())
    argv = [rg, "--no-config", "--no-messages", "--no-ignore", "--hidden", "-j", str(threads)]
    if req["fixed"]:
        argv.append("-F")
    if req["ignore_case"]:
        argv.append("-i")
    if req["stream"]:
        argv.append("--json")
    elif req["mode"] == "files":
        argv.append("-l")
    else:
        argv += ["--count-matches", "-H", "--null"]
    for p in req["patterns"]:
        argv += ["-e", p]
    argv.append("--")
    nice = shutil.which("nice") if sys.platform != "win32" else None
    return ([nice, "-n", "10"] if nice else []) + argv


def _json_bytes(obj: Any) -> bytes:
    if not isinstance(obj, dict):
        return b""
    if "text" in obj:
        return str(obj["text"]).encode("utf-8", "replace")
    try:
        return base64.b64decode(obj.get("bytes") or "")
    except (ValueError, TypeError):
        return b""


def _is_binary(path: str) -> bool:
    try:
        with open(path, "rb") as fh:
            return b"\0" in fh.read(BINARY_SNIFF)
    except OSError:
        return True


def _rg_batch(argv: List[str], batch: List[str], req: Dict[str, Any], col: _Collector) -> None:
    # ripgrep searches a file named on its command line even when it is
    # binary (up to the first NUL).  A file with a match is checked here by
    # the Python engine's rule, so both engines skip the same files.
    binary: Dict[str, bool] = {}

    def text_file(path: str) -> bool:
        if path not in binary:
            if len(binary) > 4096:
                binary.clear()
            binary[path] = _is_binary(path)
        return not binary[path]

    with tempfile.TemporaryFile() as err:
        proc = subprocess.Popen(argv + batch, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                                stderr=err, cwd=req["root"])

        def watch() -> None:
            while proc.poll() is None:
                if col.check():
                    try:
                        proc.kill()
                    except OSError:
                        pass
                    return
                time.sleep(0.1)

        threading.Thread(target=watch, name="ziya-search-watch", daemon=True).start()
        assert proc.stdout is not None
        seen = False
        try:
            for raw in proc.stdout:
                seen = True
                if req["stream"]:
                    try:
                        rec = json.loads(raw)
                    except ValueError:
                        continue
                    if rec.get("type") != "match":
                        continue
                    data = rec.get("data") or {}
                    path = _json_bytes(data.get("path")).decode("utf-8", "surrogateescape")
                    if not text_file(path):
                        continue
                    line = _json_bytes(data.get("lines"))
                    subs = data.get("submatches") or []
                    counts: Dict[str, int] = {}
                    if req["by_pattern"]:
                        for s in subs:
                            k = _fold(req, _json_bytes(s.get("match")).decode("utf-8", "replace"))
                            counts[k] = counts.get(k, 0) + 1
                    lines = None
                    if req["mode"] == "matches" and subs:
                        lines = [(int(data.get("line_number") or 0),
                                  _clip(line, int(subs[0].get("start") or 0),
                                        int(subs[0].get("end") or 0)))]
                    col.add(path, len(subs), counts, lines)
                elif req["mode"] == "files":
                    path = raw.rstrip(b"\r\n").decode("utf-8", "surrogateescape")
                    if text_file(path):
                        col.add(path)
                else:
                    name, _sep, n = raw.rstrip(b"\r\n").partition(b"\0")
                    path = name.decode("utf-8", "surrogateescape")
                    if n.isdigit() and text_file(path):
                        col.add(path, int(n))
        finally:
            proc.stdout.close()
            rc = proc.wait()
        if rc == 2 and not seen and col.stop_reason is None:
            err.seek(0)
            text = err.read(4000).decode("utf-8", "replace").strip()
            if text:
                code = "bad_pattern" if "regex" in text else "search_failed"
                raise SearchError(code, text + (" Pass fixed=true to search for the text as "
                                                "written." if code == "bad_pattern" else ""))


def _run_rg(rg: str, req: Dict[str, Any], col: _Collector,
            batches: Iterator[List[Tuple[str, int]]]) -> None:
    argv = _rg_argv(rg, req)
    for batch in batches:
        _rg_batch(argv, [p for p, _size in batch], req, col)


def compile_patterns(req: Dict[str, Any]) -> "re.Pattern[bytes]":
    parts = [re.escape(p) if req["fixed"] else p for p in req["patterns"]]
    src = parts[0] if len(parts) == 1 else "|".join(f"(?:{p})" for p in parts)
    try:
        return re.compile(src.encode("utf-8"), re.M | (re.I if req["ignore_case"] else 0))
    except re.error as e:
        raise SearchError("bad_pattern", f"The pattern is not a valid regular expression: {e}. "
                                         "Pass fixed=true to search for the text as written.") from None


def _scan_python(path: str, size: int, rx: "re.Pattern[bytes]", req: Dict[str, Any]
                 ) -> Optional[Tuple[int, Optional[Dict[str, int]], List[Tuple[int, str]]]]:
    """One file under the Python engine: ``(matches, per match text, lines)``
    or None when nothing matched, the file is binary, or it cannot be read."""
    try:
        with open(path, "rb") as fh:
            if size <= READ_WHOLE_MAX:
                buf: Any = fh.read()            # a read releases the GIL; a page fault does not
                if b"\0" in buf[:BINARY_SNIFF]:
                    return None
                return _scan_buffer(buf, rx, req, lambda a, b: buf.count(b"\n", a, b))
            with mmap.mmap(fh.fileno(), 0, access=mmap.ACCESS_READ) as mm:
                if mm.find(b"\0", 0, BINARY_SNIFF) != -1:
                    return None
                return _scan_buffer(mm, rx, req, lambda a, b: mm[a:b].count(b"\n"))
    except (OSError, ValueError):
        return None


def _scan_buffer(buf: Any, rx: "re.Pattern[bytes]", req: Dict[str, Any],
                 newlines: Callable[[int, int], int]):
    if not req["stream"] and req["mode"] == "files":
        return (0, None, []) if rx.search(buf) else None
    want_lines = req["mode"] == "matches"
    counts: Optional[Dict[str, int]] = {} if req["by_pattern"] else None
    lines: List[Tuple[int, str]] = []
    n = 0
    pos, line_no, last_no = 0, 1, 0
    size = len(buf)
    for m in rx.finditer(buf):
        s, e = m.span()
        if s == e:
            continue
        n += 1
        if counts is not None:
            k = _fold(req, m.group(0).decode("utf-8", "replace"))
            counts[k] = counts.get(k, 0) + 1
        if want_lines and len(lines) < PER_FILE_LINES:
            line_no += newlines(pos, s)
            pos = s
            if line_no != last_no:
                last_no = line_no
                ls = buf.rfind(b"\n", 0, s) + 1
                le = buf.find(b"\n", e)
                le = size if le == -1 else le
                a, b = max(ls, s - LINE_BYTES), min(le, e + LINE_BYTES)
                lines.append((line_no, _clip(bytes(buf[a:b]), s - a, e - a)))
    return (n, counts, lines) if n else None


def _run_python(req: Dict[str, Any], col: _Collector,
                batches: Iterator[List[Tuple[str, int]]]) -> None:
    rx = compile_patterns(req)
    workers = max(2, min(8, (os.cpu_count() or 4) // slots()))
    with ThreadPoolExecutor(max_workers=workers, thread_name_prefix="ziya-search-py") as pool:
        for batch in batches:
            futures = [(path, pool.submit(_scan_python, path, size, rx, req))
                       for path, size in batch]
            for path, fut in futures:
                if col.check():
                    fut.cancel()
                    continue
                res = fut.result()
                if res is not None:
                    col.add(path, res[0], res[1], res[2])


# --------------------------------------------------------------------------- #
# The service
# --------------------------------------------------------------------------- #

def search(project_root: str, *, cancelled: Optional[Callable[[], bool]] = None,
           engine: Optional[str] = None, **params: Any) -> Dict[str, Any]:
    """Run one search and return its result.  Blocks.  Raises ``SearchError``
    for a request that cannot be run; an incomplete search is a result with
    ``complete: false`` and a ``reason``."""
    req = build_request(project_root, **params)
    key = _flight_key(req) + "|" + (engine or "") + ("|fresh" if req["fresh"] else "")
    while True:
        with _lock:
            flight = _flights.get(key)
            mine = flight is None
            if mine:
                flight = _flights[key] = _Flight()
        if mine:
            break
        # The same search is running for another caller: take its result.
        if not flight.done.wait(req["timeout_s"] + 5.0):
            raise SearchError("busy", "An identical search started by another conversation is "
                                      "still running. Wait for it instead of starting a copy.")
        if flight.error is not None:
            raise flight.error
        if flight.result is not None and flight.result.get("reason") != "user_message":
            return dict(flight.result, shared=True)
    try:
        flight.result = _search(req, cancelled, engine)
        return flight.result
    except SearchError as e:
        flight.error = e
        raise
    finally:
        with _lock:
            _flights.pop(key, None)
        flight.done.set()


def _search(req: Dict[str, Any], cancelled: Optional[Callable[[], bool]],
            engine: Optional[str]) -> Dict[str, Any]:
    global _running
    name, rg = engine_name(engine)
    if name == "python":
        compile_patterns(req)                   # refuse a bad pattern before queueing
    sem = _semaphore()
    asked = time.monotonic()
    if not sem.acquire(timeout=req["timeout_s"]):
        raise SearchError("busy", f"{slots()} searches are already running on this server and "
                                  f"none finished within {req['timeout_s']:.0f} s. Nothing was "
                                  "searched. Do not start it another way (a shell grep would "
                                  "make the machine slower still): try again shortly.")
    with _lock:
        _running += 1
    started = time.monotonic()
    col = _Collector(req, started + req["timeout_s"], cancelled)
    cache_key = _flight_key(req) + "|" + name
    with _lock:
        entry = None if req["fresh"] else _cache.get(cache_key)
    try:
        batches = _batches(req, col, entry)
        try:
            if name == "rg":
                _run_rg(rg, req, col, batches)
            else:
                _run_python(req, col, batches)
        finally:
            batches.close()
        if name == "python":
            col.notes.append("ripgrep is not installed, so Python's regular expressions were "
                             "used (one core; syntax differs from ripgrep's in places).")
        if col.stop_reason is None and col.dirs is not None and col.record is not None:
            with _lock:
                _cache[cache_key] = _Entry(col.dirs, col.record)
                _cache.move_to_end(cache_key)
                while len(_cache) > CACHE_KEYS:
                    _cache.popitem(last=False)
        return col.finish(name, started, started - asked)
    except BaseException:
        col.discard()
        raise
    finally:
        with _lock:
            _running -= 1
        sem.release()


async def search_async(project_root: str, **params: Any) -> Dict[str, Any]:
    """``search`` on the service's pool, with the caller's context."""
    ctx = contextvars.copy_context()
    loop = asyncio.get_running_loop()
    return await loop.run_in_executor(
        _pool, functools.partial(ctx.run, search, project_root, **params))


def status() -> Dict[str, Any]:
    name, rg = engine_name()
    with _lock:
        return {"engine": name, "rg": rg, "slots": slots(), "running": _running,
                "in_flight": len(_flights), "cached_searches": len(_cache)}


def reset_for_tests() -> None:
    global _slots_sem, _slots_n, _running
    with _lock:
        _slots_sem, _slots_n, _running = None, 0, 0
        _flights.clear()
        _cache.clear()
    logger.debug("search_service: reset")
