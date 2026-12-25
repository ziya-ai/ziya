"""pytest plugin for scripts/mutation_check.py.  Not loaded by the normal suite.

Load with ``-p mutation_pytest_plugin`` (this directory on PYTHONPATH).  What
it does is chosen by environment variables:

MUTCHECK_ROOT       tree root (default: cwd).
MUTCHECK_MAP_OUT    write the test map to this JSONL file (see below).
MUTCHECK_SRC        comma-separated source directories whose functions are
                    mapped (default ``app``).
MUTCHECK_READ_ROOTS comma-separated directories whose files count as source
                    when a test reads them as text (default
                    ``app,frontend/src,scripts``).
MUTCHECK_DESELECT   file of node ids to drop (tests failing on the clean tree).
MUTCHECK_ONLY       file of node ids to keep; every other test is dropped.
MUTCHECK_OUT        JSONL of every test outcome and collection error.

The map says, for every test, which source it EXECUTED and which source it
READ AS TEXT.  They are different ways of depending on a file and a line
tracer sees only the first, so a mutation run that selects tests by coverage
alone never runs the tests that read source.

Records written to MUTCHECK_MAP_OUT:

  {"k": "i", "i": 7, "f": "app/x.py"}        index of a source file
  {"k": "t", "t": nodeid, "o": outcome,      one per test
   "x": [7, ...],                            files with a function it entered
   "r": [[path, kind, test_file], ...]}      source it read as text
  {"k": "f", "tf": test_file,                one per test file
   "fn": {"7": [first lines of the functions its tests entered]}}
  {"k": "r", "tf": test_file, "f": path, "kind": kind}   read during collection
  {"k": "c", "t": nodeid, "msg": ...}        collection error

Execution is recorded with sys.monitoring (PEP 669): PY_START fires once per
code object per test and is then disabled, so the cost is one callback per
function per test.  Module bodies are not counted: importing a file is not
exercising it.

Reads are recorded two ways.  An audit hook sees ``open`` of a source file
when the first frame outside the standard library is a test file; imports and
traceback formatting are left out.  ``inspect.findsource`` is wrapped as well,
because linecache serves a second ``inspect.getsource`` of the same file
without opening it.
"""
import json
import os
import sys
import sysconfig

import pytest

_ROOT = os.path.realpath(os.environ.get("MUTCHECK_ROOT") or os.getcwd())
_MAP_OUT = os.environ.get("MUTCHECK_MAP_OUT")
_OUT = os.environ.get("MUTCHECK_OUT")
_SRC = tuple(p.strip("/") + "/" for p in os.environ.get("MUTCHECK_SRC", "app").split(",") if p)
_READ_ROOTS = tuple(p.strip("/") + "/" for p in os.environ.get(
    "MUTCHECK_READ_ROOTS", "app,frontend/src,scripts").split(",") if p)
_READ_SUFFIXES = (".py", ".ts", ".tsx", ".js", ".jsx", ".css")
_STDLIB = os.path.realpath(sysconfig.get_paths()["stdlib"]) + os.sep
_TOOL = 4  # a free sys.monitoring tool id (0-2 and 5 are reserved by convention)

_only = None
_deselect = set()
_out_fh = None
_map = None
_outcome = {}


def _ids(path):
    if not path or not os.path.exists(path):
        return set()
    with open(path, encoding="utf-8") as fh:
        return {line.rstrip("\n") for line in fh if line.strip()}


def _rel(path):
    """``path`` relative to the tree root with forward slashes, or None."""
    try:
        real = os.path.realpath(path)
    except (OSError, ValueError):
        return None
    if not real.startswith(_ROOT + os.sep):
        return None
    return os.path.relpath(real, _ROOT).replace(os.sep, "/")


def _is_stdlib(filename):
    return filename.startswith("<") or (
        filename.startswith(_STDLIB) and "site-packages" not in filename)


def reader_of(frame):
    """``(kind, test_file)`` when the read made in ``frame`` was made by a
    test, else None.  ``kind`` is ``inspect`` or ``open``."""
    saw_inspect = saw_linecache = False
    while frame is not None:
        fn = frame.f_code.co_filename
        if "importlib" in fn or fn.endswith(("py_compile.py", "compileall.py", "runpy.py",
                                             "zipimport.py", "pkgutil.py")):
            return None
        if _is_stdlib(fn):
            base = os.path.basename(fn)
            if base == "inspect.py":
                saw_inspect = True
            elif base in ("linecache.py", "traceback.py"):
                saw_linecache = True
            frame = frame.f_back
            continue
        if fn == __file__:
            frame = frame.f_back
            continue
        if saw_linecache and not saw_inspect:
            return None                      # a traceback being formatted
        if "site-packages" in fn:
            if "_pytest" in fn or "pluggy" in fn:
                return None                  # pytest reading source for a report
            frame = frame.f_back
            continue
        rel = _rel(fn)
        if rel is not None and rel.startswith("tests/"):
            return ("inspect" if saw_inspect else "open"), rel
        return None                          # the application read it itself
    return None


class _Map:
    def __init__(self, out_path):
        self.fh = open(out_path, "a", encoding="utf-8")
        self.index = {}
        self.src_cache = {}
        self.read_cache = {}
        self.tf = None
        self.fn = {}
        self.cur_files = set()
        self.cur_reads = set()
        self.collecting = True

    def write(self, rec):
        self.fh.write(json.dumps(rec, separators=(",", ":")) + "\n")

    def idx(self, rel):
        i = self.index.get(rel)
        if i is None:
            i = self.index[rel] = len(self.index)
            self.write({"k": "i", "i": i, "f": rel})
        return i

    def src_rel(self, filename):
        r = self.src_cache.get(filename, 0)
        if r == 0:
            r = _rel(filename) if filename.endswith(".py") else None
            if r is not None and not r.startswith(_SRC):
                r = None
            self.src_cache[filename] = r
        return r

    def read_rel(self, path):
        if not os.path.isabs(path):
            r = _rel(path)
        else:
            r = self.read_cache.get(path, 0)
            if r == 0:
                r = self.read_cache[path] = _rel(path)
        if r is None or not r.startswith(_READ_ROOTS) or "node_modules/" in r:
            return None
        return r

    # -- execution ---------------------------------------------------------
    def on_start(self, code, offset):
        rel = self.src_rel(code.co_filename)
        if rel is not None and code.co_name != "<module>":
            i = self.idx(rel)
            self.cur_files.add(i)
            self.fn.setdefault(i, set()).add(code.co_firstlineno)
        return sys.monitoring.DISABLE

    # -- reads -------------------------------------------------------------
    def note_read(self, rel, frame):
        who = reader_of(frame)
        if who is None:
            return
        kind, tf = who
        if self.collecting:
            self.write({"k": "r", "tf": tf, "f": rel, "kind": kind})
        else:
            self.cur_reads.add((rel, kind, tf))

    def on_audit(self, event, args):
        if event != "open" or self.fh is None:
            return
        try:
            path, mode = args[0], args[1]
            if not isinstance(path, str) or not path.endswith(_READ_SUFFIXES):
                return
            if isinstance(mode, str):
                if any(c in mode for c in "wax+"):
                    return
            elif len(args) > 2 and isinstance(args[2], int) and args[2] & (os.O_WRONLY | os.O_RDWR):
                return
            rel = self.read_rel(path)
            if rel is not None:
                self.note_read(rel, sys._getframe(1))
        except Exception:  # noqa: BLE001 -- an audit hook must never break the test
            pass

    # -- lifecycle ---------------------------------------------------------
    def start(self):
        mon = sys.monitoring
        mon.use_tool_id(_TOOL, "mutcheck")
        mon.register_callback(_TOOL, mon.events.PY_START, self.on_start)
        mon.set_events(_TOOL, mon.events.PY_START)
        sys.addaudithook(self.on_audit)
        import inspect
        original = inspect.findsource

        def findsource(obj):
            try:
                src = inspect.getsourcefile(obj) or inspect.getfile(obj)
                rel = self.read_rel(src) if isinstance(src, str) else None
                if rel is not None and self.fh is not None:
                    self.note_read(rel, sys._getframe(1))
            except Exception:  # noqa: BLE001 -- recording never changes the result
                pass
            return original(obj)

        inspect.findsource = findsource

    def flush_file(self):
        if self.tf is not None and self.fn:
            self.write({"k": "f", "tf": self.tf,
                        "fn": {str(i): sorted(v) for i, v in self.fn.items()}})
        self.fn = {}

    def begin(self, nodeid):
        tf = nodeid.split("::")[0]
        if tf != self.tf:
            self.flush_file()
            self.tf = tf
        self.collecting = False
        self.cur_files = set()
        self.cur_reads = set()
        sys.monitoring.restart_events()

    def end(self, nodeid, outcome):
        rec = {"k": "t", "t": nodeid, "o": outcome, "x": sorted(self.cur_files)}
        if self.cur_reads:
            rec["r"] = sorted(list(r) for r in self.cur_reads)
        self.write(rec)
        self.fh.flush()

    def stop(self):
        self.flush_file()
        try:
            sys.monitoring.set_events(_TOOL, 0)
            sys.monitoring.free_tool_id(_TOOL)
        except Exception:  # noqa: BLE001 -- interpreter shutdown
            pass
        fh, self.fh = self.fh, None
        fh.close()


def pytest_configure(config):
    global _only, _deselect, _out_fh, _map
    _deselect = _ids(os.environ.get("MUTCHECK_DESELECT"))
    only = os.environ.get("MUTCHECK_ONLY")
    _only = _ids(only) if only else None
    if _OUT:
        _out_fh = open(_OUT, "a", encoding="utf-8")
    if _MAP_OUT:
        _map = _Map(_MAP_OUT)
        _map.start()


def pytest_collection_modifyitems(session, config, items):
    if not _deselect and _only is None:
        return
    keep, drop = [], []
    for it in items:
        gone = it.nodeid in _deselect or (_only is not None and it.nodeid not in _only)
        (drop if gone else keep).append(it)
    if drop:
        config.hook.pytest_deselected(items=drop)
        items[:] = keep


def _emit(rec):
    if _out_fh:
        _out_fh.write(json.dumps(rec) + "\n")
        _out_fh.flush()


def _last_line(report):
    try:
        return str(report.longrepr).strip().splitlines()[-1][:300]
    except Exception:  # noqa: BLE001 -- best effort
        return ""


@pytest.hookimpl(hookwrapper=True)
def pytest_runtest_protocol(item, nextitem):
    if _map is not None:
        _map.begin(item.nodeid)
    yield
    if _map is not None:
        _map.end(item.nodeid, _outcome.pop(item.nodeid, "unknown"))


def pytest_runtest_logreport(report):
    cur = _outcome.get(report.nodeid)
    if report.failed:
        _outcome[report.nodeid] = "failed" if report.when == "call" else f"error:{report.when}"
        _emit({"nodeid": report.nodeid, "when": report.when, "outcome": "failed",
               "msg": _last_line(report)})
    elif report.skipped and cur is None:
        _outcome[report.nodeid] = "skipped"
    elif report.when == "call" and report.passed:
        if cur is None:
            _outcome[report.nodeid] = "passed"
        _emit({"nodeid": report.nodeid, "when": "call", "outcome": "passed"})


def pytest_collectreport(report):
    if report.failed:
        msg = _last_line(report)
        _emit({"nodeid": report.nodeid, "when": "collect", "outcome": "error", "msg": msg})
        if _map is not None:
            _map.write({"k": "c", "t": report.nodeid, "msg": msg})


def pytest_unconfigure(config):
    global _out_fh, _map
    if _map is not None:
        _map.stop()
        _map = None
    if _out_fh:
        _out_fh.close()
        _out_fh = None
