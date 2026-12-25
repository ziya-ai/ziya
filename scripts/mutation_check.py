#!/usr/bin/env python3
"""Mutation checks: does a test notice when one small thing in the code changes?

A mutant is the source with one change (a comparison flipped, ``and`` swapped
for ``or``, a ``not`` dropped, a constant changed, a statement replaced by
``pass``).  The tests that depend on the changed code are run against it.  A
mutant no test fails on is a SURVIVOR: a located example of a bug the suite
would let through.  Survivors are a report to read, not a score to gate on:
some mutants cannot change behaviour (dead code, a value never read), and
those can only be told apart by reading them.

Nothing here touches the working tree.  Every run happens in a private copy.

    python3 scripts/mutation_check.py copy  --dest /tmp/mutcheck/tree
    python3 scripts/mutation_check.py map   --copy /tmp/mutcheck/tree --out /tmp/mutcheck/map
    python3 scripts/mutation_check.py gen   --copy /tmp/mutcheck/tree --diff HEAD~1 --out m.jsonl
    python3 scripts/mutation_check.py run   --copy /tmp/mutcheck/tree --map /tmp/mutcheck/map \
                                            --mutants m.jsonl --out /tmp/mutcheck/run1
    python3 scripts/mutation_check.py report --out /tmp/mutcheck/run1

``map`` runs the suite once under scripts/mutation_pytest_plugin.py and
records, per test, which source functions it entered and which source files
it read as text.  It is also the baseline: tests that do not pass on the clean
tree are left out of every mutant run.  The map goes stale as the tree
changes; ``run`` refuses a map made from a different copy.

``gen`` lists candidates in the files given (``--files``), or on the lines a
git diff added (``--diff BASE``), and can draw a seeded sample.

``run`` selects tests per mutant from the map, never by module name: the test
files that entered the mutated function, plus the test files that read the
mutated file as text.  A kill is counted only when the failing test fails
alone on the mutant and passes alone on the clean file.
"""
from __future__ import annotations

import argparse
import ast
import bisect
import concurrent.futures
import hashlib
import io
import json
import os
import random
import re
import shutil
import signal
import subprocess
import sys
import threading
import time
import tokenize
import warnings
from typing import Any, Callable, Dict, Iterable, List, Optional, Sequence, Set, Tuple

HERE = os.path.dirname(os.path.realpath(__file__))
REPO = os.path.dirname(HERE)
PLUGIN = "mutation_pytest_plugin"
# Never run: spends real tokens against a live server.
EXCLUDE_TESTS = ("tests/test_api_smoke.py",)
TOP_SKIP = {".ziya", "node_modules", "dist", ".mypy_cache", ".pytest_cache", ".ruff_cache",
            ".DS_Store", "build"}
SUB_SKIP = {"frontend/node_modules", "frontend/build"}
ARM_TIMEOUT_S = 3600
OPERATORS = ("CMP", "BOOL", "NOT", "CONST", "DEL")

CMP_SWAP = {ast.Eq: "!=", ast.NotEq: "==", ast.Lt: "<=", ast.LtE: "<", ast.Gt: ">=",
            ast.GtE: ">", ast.In: "not in", ast.NotIn: "in", ast.Is: "is not", ast.IsNot: "is"}
LOG_ROOTS = {"logger", "logging", "log", "_logger", "LOGGER", "_log"}


# --------------------------------------------------------------------------- #
# Candidates
# --------------------------------------------------------------------------- #

def _is_log_call(node: ast.AST) -> bool:
    if not isinstance(node, ast.Call):
        return False
    f = node.func
    if isinstance(f, ast.Name) and f.id == "print":
        return True
    while isinstance(f, ast.Attribute):
        if isinstance(f.value, ast.Name) and f.value.id in LOG_ROOTS:
            return True
        f = f.value
    return False


class _Src:
    """Character offsets of (line, column) positions in a source text."""

    def __init__(self, text: str):
        self.lines = text.splitlines(keepends=True)
        self.starts = [0]
        for ln in self.lines:
            self.starts.append(self.starts[-1] + len(ln))

    def off(self, line: int, byte_col: int) -> int:
        raw = self.lines[line - 1].encode("utf-8")[:byte_col]
        return self.starts[line - 1] + len(raw.decode("utf-8"))

    def off_char(self, line: int, char_col: int) -> int:
        return self.starts[line - 1] + char_col


def _function_spans(tree: ast.AST) -> List[Tuple[int, int, str]]:
    """``(first line, last line, qualified name)`` of every function.  The
    first line is its first decorator's, which is a code object's
    ``co_firstlineno`` and so the key the test map uses."""
    out: List[Tuple[int, int, str]] = []

    def rec(node: ast.AST, prefix: str) -> None:
        for ch in ast.iter_child_nodes(node):
            if isinstance(ch, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                q = f"{prefix}.{ch.name}" if prefix else ch.name
                if not isinstance(ch, ast.ClassDef):
                    first = min([ch.lineno] + [d.lineno for d in ch.decorator_list])
                    out.append((first, ch.end_lineno or ch.lineno, q))
                rec(ch, q)
            else:
                rec(ch, prefix)

    rec(tree, "")
    return out


def _enclosing(spans: Sequence[Tuple[int, int, str]], line: int) -> Tuple[Optional[int], Optional[str]]:
    best = None
    for a, b, q in spans:
        if a <= line <= b and (best is None or b - a < best[1] - best[0]):
            best = (a, b, q)
    return (best[0], best[2]) if best else (None, None)


def _parse(text: str) -> ast.AST:
    with warnings.catch_warnings():
        warnings.simplefilter("ignore", SyntaxWarning)
        return ast.parse(text)


def is_valid(text: str, c: Dict[str, Any], base_dump: str) -> bool:
    """The mutant parses and its syntax tree differs from the original's."""
    try:
        return ast.dump(_parse(text[:c["start"]] + c["new"] + text[c["end"]:])) != base_dump
    except SyntaxError:
        return False


def candidates(text: str, validate: bool = True) -> List[Dict[str, Any]]:
    """Every single-point mutation of ``text``: ``{op, start, end, new, old,
    line, func, func_line}`` with character offsets.

    Left out: anything inside a logging or print call, docstrings, and any
    change that does not parse or leaves the syntax tree as it was.  A test is
    not expected to pin log text.

    ``validate=False`` skips that last check, which parses the file once per
    candidate: a caller that draws a sample checks only what it draws
    (``is_valid``).
    """
    tree = _parse(text)
    base_dump = ast.dump(tree)
    src = _Src(text)
    spans = _function_spans(tree)
    banned: Set[int] = set()
    for n in ast.walk(tree):
        if _is_log_call(n):
            banned.update(id(m) for m in ast.walk(n))
        if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef, ast.Module)):
            b = n.body
            if b and isinstance(b[0], ast.Expr) and isinstance(getattr(b[0], "value", None), ast.Constant) \
                    and isinstance(b[0].value.value, str):
                banned.update((id(b[0]), id(b[0].value)))

    toks = [(src.off_char(*t.start), src.off_char(*t.end), t.string)
            for t in tokenize.generate_tokens(io.StringIO(text).readline)]
    tok_starts = [t[0] for t in toks]

    def between(a: int, b: int, want: Set[str]) -> List[Tuple[int, int, str]]:
        found = []
        i = bisect.bisect_left(tok_starts, a)
        while i < len(toks) and toks[i][0] < b:
            o, e, s = toks[i]
            if e <= b and s in want:
                found.append((o, e, s))
            i += 1
        return found

    raw: List[Tuple[str, int, int, str, int]] = []
    for n in ast.walk(tree):
        if id(n) in banned or not hasattr(n, "lineno"):
            continue
        if isinstance(n, ast.Compare):
            prev = n.left
            for op, comp in zip(n.ops, n.comparators):
                ts = between(src.off(prev.end_lineno, prev.end_col_offset),
                             src.off(comp.lineno, comp.col_offset),
                             {"==", "!=", "<", "<=", ">", ">=", "in", "not", "is"})
                if ts:
                    raw.append(("CMP", ts[0][0], ts[-1][1], CMP_SWAP[type(op)], n.lineno))
                prev = comp
        elif isinstance(n, ast.BoolOp):
            word = "and" if isinstance(n.op, ast.And) else "or"
            for left, right in zip(n.values, n.values[1:]):
                ts = between(src.off(left.end_lineno, left.end_col_offset),
                             src.off(right.lineno, right.col_offset), {word})
                if ts:
                    raw.append(("BOOL", ts[0][0], ts[0][1], "or" if word == "and" else "and",
                                left.end_lineno))
        elif isinstance(n, ast.UnaryOp) and isinstance(n.op, ast.Not):
            raw.append(("NOT", src.off(n.lineno, n.col_offset),
                        src.off(n.operand.lineno, n.operand.col_offset), "", n.lineno))
        elif isinstance(n, ast.Constant) and type(n.value) in (bool, int):
            new = str(not n.value) if isinstance(n.value, bool) else str(n.value + 1)
            raw.append(("CONST", src.off(n.lineno, n.col_offset),
                        src.off(n.end_lineno, n.end_col_offset), new, n.lineno))
        elif isinstance(n, (ast.Assign, ast.AugAssign, ast.Return, ast.Raise, ast.Continue,
                            ast.Break, ast.Delete)) or (isinstance(n, ast.AnnAssign) and n.value) or \
                (isinstance(n, ast.Expr) and isinstance(n.value, (ast.Call, ast.Await))
                 and not _is_log_call(n.value)
                 and not (isinstance(n.value, ast.Await) and _is_log_call(n.value.value))):
            raw.append(("DEL", src.off(n.lineno, n.col_offset),
                        src.off(n.end_lineno, n.end_col_offset), "pass", n.lineno))

    out: List[Dict[str, Any]] = []
    seen: Set[Tuple[int, int, str]] = set()
    for op, a, b, new, line in sorted(raw, key=lambda x: (x[1], x[0])):
        if (a, b, op) in seen:
            continue
        seen.add((a, b, op))
        func_line, func = _enclosing(spans, line)
        c = {"op": op, "start": a, "end": b, "new": new, "old": text[a:b], "line": line,
             "func": func, "func_line": func_line}
        if not validate or is_valid(text, c, base_dump):
            out.append(c)
    return out


_HUNK = re.compile(r"^@@ -\d+(?:,\d+)? \+(\d+)(?:,(\d+))? @@")


def added_lines(diff_text: str) -> Dict[str, Set[int]]:
    """``{path: line numbers added or changed}`` of a ``git diff -U0``."""
    out: Dict[str, Set[int]] = {}
    path = None
    for line in diff_text.splitlines():
        if line.startswith("+++ "):
            path = line[6:] if line.startswith("+++ b/") else None
        elif path and (m := _HUNK.match(line)):
            start, count = int(m.group(1)), int(m.group(2) or 1)
            out.setdefault(path, set()).update(range(start, start + count))
    return out


def sample(rows: List[Dict[str, Any]], n: Optional[int], per_file: Optional[int], seed: int,
           keep: Optional[Callable[[Dict[str, Any]], bool]] = None) -> List[Dict[str, Any]]:
    """A seeded draw: ``per_file`` from each file, then ``n`` overall.  With
    ``keep``, a drawn row it rejects is passed over and the next one drawn."""
    rng = random.Random(seed)

    def draw(pool: List[Dict[str, Any]], k: Optional[int]) -> List[Dict[str, Any]]:
        pool = list(pool)
        rng.shuffle(pool)
        out: List[Dict[str, Any]] = []
        for r in pool:
            if k is not None and len(out) >= k:
                break
            if keep is None or keep(r):
                out.append(r)
        return out

    if per_file is not None:
        by: Dict[str, List[Dict[str, Any]]] = {}
        for r in rows:
            by.setdefault(r["file"], []).append(r)
        rows = [r for f in sorted(by) for r in draw(by[f], per_file)]
        keep = None
    if n is not None or keep is not None:
        rows = draw(rows, n)
    return sorted(rows, key=lambda r: (r["file"], r["start"], r["op"]))


# --------------------------------------------------------------------------- #
# The private copy
# --------------------------------------------------------------------------- #

def _sha(path: str) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def tree_digest(root: str, tops: Iterable[str] = ("app", "tests")) -> str:
    """One hash over every .py under ``tops``: the identity of a copy."""
    h = hashlib.sha256()
    for top in tops:
        for dp, dn, fn in os.walk(os.path.join(root, top)):
            dn[:] = sorted(d for d in dn if d != "__pycache__")
            for f in sorted(fn):
                if f.endswith(".py"):
                    p = os.path.join(dp, f)
                    h.update(os.path.relpath(p, root).encode())
                    h.update(_sha(p).encode())
    return h.hexdigest()


def make_copy(src: str, dest: str) -> None:
    """Copy the tree, leaving out operator state, node_modules, build output
    and caches.  ``.git`` is kept: tests read it."""
    src = os.path.realpath(src)

    def ignore(d: str, names: List[str]) -> Set[str]:
        rel = os.path.relpath(d, src).replace(os.sep, "/")
        out = set()
        for n in names:
            p = n if rel == "." else f"{rel}/{n}"
            if (rel == "." and n in TOP_SKIP) or p in SUB_SKIP or n == "__pycache__":
                out.add(n)
        return out

    shutil.rmtree(dest, ignore_errors=True)
    shutil.copytree(src, dest, symlinks=True, ignore=ignore)


def clone(src: str, dest: str) -> None:
    """A worker's copy of the copy: a copy-on-write clone where the
    filesystem has one (APFS), else a plain copy."""
    shutil.rmtree(dest, ignore_errors=True)
    os.makedirs(os.path.dirname(dest), exist_ok=True)
    if sys.platform == "darwin":
        if subprocess.run(["cp", "-cR", src, dest], capture_output=True).returncode == 0:
            return
        shutil.rmtree(dest, ignore_errors=True)
    shutil.copytree(src, dest, symlinks=True)


# --------------------------------------------------------------------------- #
# Running pytest in a copy
# --------------------------------------------------------------------------- #

def _env(copy: str, extra: Dict[str, str]) -> Dict[str, str]:
    env = {k: v for k, v in os.environ.items()
           if not k.startswith(("ZIYA_", "MUTCHECK_", "PYTEST_"))}
    env.update({"ZIYA_SMOKE_URL": "http://127.0.0.1:9", "PYTHONDONTWRITEBYTECODE": "1",
                "PYTHONPATH": os.pathsep.join([copy, HERE]), "MUTCHECK_ROOT": copy})
    env.update(extra)
    return env


def run_pytest(copy: str, args: Sequence[str], *, env: Optional[Dict[str, str]] = None,
               out: Optional[str] = None, stop_first: bool = False,
               timeout: float = ARM_TIMEOUT_S, log: Optional[str] = None) -> Dict[str, Any]:
    """One pytest process in ``copy``.  ``{rc, secs, recs}``: ``rc`` is the
    exit code or ``"timeout"``; ``recs`` the outcome records of ``out``."""
    extra = dict(env or {})
    if out:
        if os.path.exists(out):
            os.remove(out)
        extra["MUTCHECK_OUT"] = out
    cmd = [sys.executable, "-B", "-m", "pytest", "-p", "no:randomly", "-p", "no:cacheprovider",
           "-q", "-o", "addopts=", "-m", "not integration", "-p", PLUGIN]
    if stop_first:
        cmd.append("-x")
    t = time.time()
    sink = open(log, "w") if log else subprocess.DEVNULL
    try:
        p = subprocess.Popen(cmd + list(args), cwd=copy, env=_env(copy, extra), stdout=sink,
                             stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL,
                             start_new_session=True)
        try:
            rc: Any = p.wait(timeout=timeout)
        except subprocess.TimeoutExpired:
            os.killpg(p.pid, signal.SIGKILL)
            p.wait()
            rc = "timeout"
    finally:
        if log:
            sink.close()
    recs = []
    if out and os.path.exists(out):
        with open(out, encoding="utf-8") as fh:
            recs = [json.loads(line) for line in fh if line.strip()]
    return {"rc": rc, "secs": round(time.time() - t, 1), "recs": recs}


def test_files(copy: str) -> List[str]:
    out = []
    for dp, dn, fn in os.walk(os.path.join(copy, "tests")):
        dn[:] = [d for d in dn if d not in ("__pycache__", "temp")]
        for f in fn:
            if f.startswith("test_") and f.endswith(".py"):
                rel = os.path.relpath(os.path.join(dp, f), copy).replace(os.sep, "/")
                if rel not in EXCLUDE_TESTS:
                    out.append(rel)
    return sorted(out)


# --------------------------------------------------------------------------- #
# The test map
# --------------------------------------------------------------------------- #

class TestMap:
    """What ``map`` recorded, joined across shards.

    ``entered[source file][first line of a function]`` and
    ``executed[source file]`` are sets of test files; ``readers[source file]``
    the test files that read it as text; ``bad`` the node ids that did not
    pass; ``tests[node id]`` each test's ``(files executed, files read)``.
    """
    __test__ = False  # not a pytest class

    def __init__(self, map_dir: str):
        self.dir = map_dir
        self.entered: Dict[str, Dict[int, Set[str]]] = {}
        self.executed: Dict[str, Set[str]] = {}
        self.readers: Dict[str, Set[str]] = {}
        self.bad: Set[str] = set()
        self.tests: Dict[str, Tuple[frozenset, frozenset]] = {}
        self.breadth: Dict[str, int] = {}
        with open(os.path.join(map_dir, "meta.json"), encoding="utf-8") as fh:
            self.meta = json.load(fh)
        for name in sorted(os.listdir(map_dir)):
            if name.startswith("shard_") and name.endswith(".jsonl"):
                self._load(os.path.join(map_dir, name))

    def _load(self, path: str) -> None:
        index: Dict[int, str] = {}
        with open(path, encoding="utf-8") as fh:
            for line in fh:
                r = json.loads(line)
                k = r["k"]
                if k == "i":
                    index[r["i"]] = r["f"]
                elif k == "t":
                    files = frozenset(index[i] for i in r.get("x", ()))
                    reads = frozenset(x[0] for x in r.get("r", ()))
                    self.tests[r["t"]] = (files, reads)
                    tf = r["t"].split("::")[0]
                    if r["o"] not in ("passed", "skipped"):
                        self.bad.add(r["t"])
                    for f in files:
                        self.executed.setdefault(f, set()).add(tf)
                    for f, _kind, reader in r.get("r", ()):
                        self.readers.setdefault(f, set()).update((tf, reader))
                elif k == "f":
                    n = 0
                    for i, lines in r["fn"].items():
                        per = self.entered.setdefault(index[int(i)], {})
                        n += len(lines)
                        for ln in lines:
                            per.setdefault(ln, set()).add(r["tf"])
                    self.breadth[r["tf"]] = self.breadth.get(r["tf"], 0) + n
                elif k == "r":
                    self.readers.setdefault(r["f"], set()).add(r["tf"])
                elif k == "c":
                    self.bad.add(r["t"])

    def covering(self, mutant: Dict[str, Any]) -> Set[str]:
        """Test files that entered the mutated function; for a mutant outside
        any function, those that entered any function of its file."""
        per = self.entered.get(mutant["file"], {})
        if mutant.get("func_line") in per:
            return set(per[mutant["func_line"]])
        if mutant.get("func_line") is None:
            return set(self.executed.get(mutant["file"], ()))
        return set()

    def text_readers(self, mutant: Dict[str, Any]) -> Set[str]:
        return {f for f in self.readers.get(mutant["file"], ()) if f.startswith("tests/")
                and os.path.basename(f).startswith("test_")}

    def text_only_tests(self, source: str) -> Set[str]:
        """Node ids that read ``source`` (themselves, or their file while it
        was collected) and entered none of its functions."""
        files = self.readers.get(source, set())
        return {t for t, (ex, _rd) in self.tests.items()
                if t.split("::")[0] in files and source not in ex}

    def executing_tests(self, source: str, files: Set[str]) -> Set[str]:
        return {t for t, (ex, _rd) in self.tests.items()
                if source in ex and t.split("::")[0] in files}

    def order(self, files: Iterable[str]) -> List[str]:
        """Narrow tests first: a file that enters few functions is the likelier
        to be about the one mutated, so a kill comes sooner."""
        return sorted(files, key=lambda f: (self.breadth.get(f, 0), f))


def cmd_map(args: argparse.Namespace) -> int:
    copy = os.path.realpath(args.copy)
    os.makedirs(args.out, exist_ok=True)
    for old in os.listdir(args.out):
        if old.startswith("shard_"):
            os.remove(os.path.join(args.out, old))
    files = args.tests or test_files(copy)
    files = sorted(files, key=lambda f: -os.path.getsize(os.path.join(copy, f)))
    buckets: List[List[str]] = [[] for _ in range(max(1, args.shards))]
    for i, f in enumerate(files):
        buckets[i % len(buckets)].append(f)
    t0 = time.time()

    def shard(n: int) -> Dict[str, Any]:
        out = os.path.join(args.out, f"shard_{n}.jsonl")
        r = run_pytest(copy, sorted(buckets[n]), timeout=args.timeout,
                       env={"MUTCHECK_MAP_OUT": out, "MUTCHECK_SRC": args.src},
                       log=os.path.join(args.out, f"shard_{n}.log"))
        print(f"shard {n}: rc={r['rc']} {r['secs']}s {len(buckets[n])} files", flush=True)
        return r

    with concurrent.futures.ThreadPoolExecutor(len(buckets)) as ex:
        results = list(ex.map(shard, range(len(buckets))))
    meta = {"copy": copy, "tree_digest": tree_digest(copy), "src": args.src,
            "test_files": len(files), "shards": len(buckets), "secs": round(time.time() - t0, 1),
            "rc": [r["rc"] for r in results], "made_at": time.time()}
    with open(os.path.join(args.out, "meta.json"), "w", encoding="utf-8") as fh:
        json.dump(meta, fh, indent=1)
    m = TestMap(args.out)
    print(json.dumps({"tests": len(m.tests), "not_passing": len(m.bad),
                      "source_files_executed": len(m.executed),
                      "source_files_read_as_text": len(m.readers), "secs": meta["secs"]}))
    return 0


# --------------------------------------------------------------------------- #
# gen
# --------------------------------------------------------------------------- #

def cmd_gen(args: argparse.Namespace) -> int:
    copy = os.path.realpath(args.copy)
    wanted: Dict[str, Optional[Set[int]]] = {f: None for f in (args.files or [])}
    if args.diff:
        diff = subprocess.run(["git", "diff", "-U0", args.diff, "--", "*.py"], cwd=args.repo,
                              capture_output=True, text=True, check=True).stdout
        for path, lines in added_lines(diff).items():
            if path.startswith(tuple(s.strip("/") + "/" for s in args.src.split(","))):
                wanted.setdefault(path, set())
                if wanted[path] is not None:
                    wanted[path].update(lines)
    rows: List[Dict[str, Any]] = []
    dumps: Dict[str, Tuple[str, str]] = {}
    for rel in sorted(wanted):
        path = os.path.join(copy, rel)
        if not os.path.isfile(path):
            print(f"skipped {rel}: not in the copy", file=sys.stderr)
            continue
        with open(path, encoding="utf-8") as fh:
            text = fh.read()
        try:
            cands = candidates(text, validate=False)
            dumps[rel] = (text, ast.dump(_parse(text)))
        except SyntaxError as e:
            print(f"skipped {rel}: {e}", file=sys.stderr)
            continue
        lines = wanted[rel]
        ops = set(args.ops.split(","))
        rows += [dict(c, file=rel) for c in cands
                 if c["op"] in ops and (lines is None or c["line"] in lines)]
    total = len(rows)
    rows = sample(rows, args.sample, args.per_file, args.seed,
                  keep=lambda r: is_valid(*dumps[r["file"]][:1], r, dumps[r["file"]][1]))
    for i, r in enumerate(rows):
        r["id"] = f"{r['file']}:{r['line']}:{r['op']}:{r['start']}"
    with open(args.out, "w", encoding="utf-8") as fh:
        for r in rows:
            fh.write(json.dumps(r) + "\n")
    print(json.dumps({"candidates": total, "written": len(rows), "files": len(wanted),
                      "seed": args.seed, "out": args.out}))
    return 0


# --------------------------------------------------------------------------- #
# run
# --------------------------------------------------------------------------- #

def _apply(copy: str, m: Dict[str, Any]) -> Tuple[str, str, str]:
    path = os.path.join(copy, m["file"])
    with open(path, encoding="utf-8") as fh:
        text = fh.read()
    if text[m["start"]:m["end"]] != m["old"]:
        raise RuntimeError(f"{m['id']}: the copy's {m['file']} is not the file the mutant was "
                           "generated from")
    digest = _sha(path)
    with open(path, "w", encoding="utf-8") as fh:
        fh.write(text[:m["start"]] + m["new"] + text[m["end"]:])
    return path, text, digest


def _restore(path: str, text: str, digest: str) -> None:
    with open(path, "w", encoding="utf-8") as fh:
        fh.write(text)
    if _sha(path) != digest:
        raise RuntimeError(f"restore failed for {path}")


def _write_ids(path: str, ids: Iterable[str]) -> str:
    with open(path, "w", encoding="utf-8") as fh:
        fh.write("\n".join(sorted(ids)) + "\n")
    return path


def run_arm(copy: str, m: Dict[str, Any], files: List[str], bad: Set[str], scratch: str,
            only: Optional[Set[str]] = None, timeout: float = ARM_TIMEOUT_S) -> Dict[str, Any]:
    """Run ``files`` (restricted to node ids ``only`` when given) against one
    mutant in ``copy``.  The copy is clean on return."""
    if not files or (only is not None and not only):
        return {"verdict": "no_tests", "test_files": 0}
    os.makedirs(scratch, exist_ok=True)
    env: Dict[str, str] = {}
    if only is not None:
        env["MUTCHECK_ONLY"] = _write_ids(os.path.join(scratch, "only.txt"), only)
    flaky: List[str] = []
    secs = 0.0
    for _attempt in range(3):
        env["MUTCHECK_DESELECT"] = _write_ids(os.path.join(scratch, "deselect.txt"),
                                              set(bad) | set(flaky))
        path, text, digest = _apply(copy, m)
        restored = False
        try:
            run = run_pytest(copy, files, env=env, out=os.path.join(scratch, "run.jsonl"),
                             stop_first=True, timeout=timeout,
                             log=os.path.join(scratch, "run.log"))
            secs += run["secs"]
            fails = [r for r in run["recs"] if r["outcome"] != "passed"]
            passed = sum(1 for r in run["recs"] if r["outcome"] == "passed")
            if run["rc"] == "timeout":
                return {"verdict": "inconclusive", "how": "timeout", "secs": secs}
            if run["rc"] == 0:
                return {"verdict": "survived", "tests_passed": passed, "secs": secs,
                        "test_files": len(files)}
            if run["rc"] == 5 and not fails:
                return {"verdict": "no_tests", "test_files": len(files), "secs": secs}
            if not fails:
                return {"verdict": "inconclusive", "how": f"pytest rc={run['rc']}, no test report",
                        "secs": secs}
            first = fails[0]
            if first["when"] == "collect":
                # A test file that cannot be imported against the mutant.
                target = [first["nodeid"].split("::")[0]]
            else:
                target = [first["nodeid"]]
            confirm_env = {"MUTCHECK_DESELECT": env["MUTCHECK_DESELECT"]}
            on_mutant = run_pytest(copy, target, env=confirm_env, timeout=timeout,
                                   out=os.path.join(scratch, "confirm_mutant.jsonl"))
            _restore(path, text, digest)
            restored = True
            on_clean = run_pytest(copy, target, env=confirm_env, timeout=timeout,
                                  out=os.path.join(scratch, "confirm_clean.jsonl"))
            secs += on_mutant["secs"] + on_clean["secs"]
            if on_mutant["rc"] != 0 and on_clean["rc"] == 0:
                return {"verdict": "killed", "killer": first["nodeid"], "phase": first["when"],
                        "msg": first.get("msg"), "secs": secs, "test_files": len(files),
                        "flaky": flaky}
            flaky.append(first["nodeid"])
        finally:
            if not restored:
                _restore(path, text, digest)
    return {"verdict": "inconclusive", "how": "unconfirmed failures", "flaky": flaky, "secs": secs}


def arms_for(tm: TestMap, m: Dict[str, Any], arms: Sequence[str],
             max_files: Optional[int]) -> Dict[str, Tuple[List[str], Optional[Set[str]]]]:
    """``{arm: (test files, node ids to keep or None)}``.

    ``all``  every test file that entered the function or read the file.
    ``exec`` the tests that executed the mutated file, in the files that
             entered the mutated function.
    ``text`` the tests that read the file as text and executed none of it.
    """
    out: Dict[str, Tuple[List[str], Optional[Set[str]]]] = {}
    cov = tm.covering(m)
    for arm in arms:
        if arm == "all":
            files, only = cov | tm.text_readers(m), None
        elif arm == "exec":
            only = tm.executing_tests(m["file"], cov)
            files = {t.split("::")[0] for t in only}
        elif arm == "text":
            only = tm.text_only_tests(m["file"])
            files = {t.split("::")[0] for t in only}
        else:
            raise SystemExit(f"unknown arm {arm!r}")
        ordered = [f for f in tm.order(files) if f not in EXCLUDE_TESTS]
        if max_files is not None:
            ordered = ordered[:max_files]
        out[arm] = (ordered, only)
    return out


def cmd_run(args: argparse.Namespace) -> int:
    copy = os.path.realpath(args.copy)
    tm = TestMap(args.map)
    if tm.meta.get("tree_digest") != tree_digest(copy):
        print("The map was made from a different tree than this copy. Run map again.",
              file=sys.stderr)
        return 2
    with open(args.mutants, encoding="utf-8") as fh:
        mutants = [json.loads(line) for line in fh if line.strip()]
    os.makedirs(args.out, exist_ok=True)
    results = os.path.join(args.out, "results.jsonl")
    done: Set[Tuple[str, str]] = set()
    if os.path.exists(results):
        with open(results, encoding="utf-8") as fh:
            done = {(r["id"], r["arm"]) for r in map(json.loads, fh)}
    arms = args.arms.split(",")
    lock = threading.Lock()
    workers = max(1, args.jobs)
    free = list(range(workers))
    work_root = os.path.join(args.out, "work")
    for w in range(workers):
        clone(copy, os.path.join(work_root, f"w{w}"))

    def one(m: Dict[str, Any]) -> None:
        with lock:
            w = free.pop()
        try:
            wcopy = os.path.join(work_root, f"w{w}")
            for arm, (files, only) in arms_for(tm, m, arms, args.max_files).items():
                if (m["id"], arm) in done:
                    continue
                scratch = os.path.join(args.out, "scratch", f"w{w}")
                v = run_arm(wcopy, m, files, tm.bad, scratch, only, args.timeout)
                v.update({k: m[k] for k in ("id", "file", "line", "op", "new", "func")},
                         old=m["old"][:160], arm=arm)
                with lock:
                    with open(results, "a", encoding="utf-8") as fh:
                        fh.write(json.dumps(v) + "\n")
                    print(f"{m['file']}:{m['line']} {m['op']} [{arm}] {v['verdict']} "
                          f"{v.get('killer', v.get('how', ''))} {v.get('secs', 0)}s", flush=True)
        finally:
            with lock:
                free.append(w)

    with concurrent.futures.ThreadPoolExecutor(workers) as ex:
        for f in [ex.submit(one, m) for m in mutants]:
            f.result()
    shutil.rmtree(work_root, ignore_errors=True)
    return cmd_report(args)


# --------------------------------------------------------------------------- #
# report
# --------------------------------------------------------------------------- #

def load_results(out_dir: str) -> List[Dict[str, Any]]:
    with open(os.path.join(out_dir, "results.jsonl"), encoding="utf-8") as fh:
        return [json.loads(line) for line in fh if line.strip()]


def summarize(rows: List[Dict[str, Any]]) -> Dict[str, Dict[str, int]]:
    out: Dict[str, Dict[str, int]] = {}
    for r in rows:
        arm = out.setdefault(r["arm"], {})
        arm[r["verdict"]] = arm.get(r["verdict"], 0) + 1
    return out


def cmd_report(args: argparse.Namespace) -> int:
    rows = load_results(args.out)
    print(json.dumps(summarize(rows), indent=1, sort_keys=True))
    for r in rows:
        if r["verdict"] in ("survived", "no_tests"):
            why = "no test depends on it" if r["verdict"] == "no_tests" else \
                f"{r.get('tests_passed', 0)} tests passed"
            print(f"SURVIVED [{r['arm']}] {r['file']}:{r['line']} {r['op']} "
                  f"{r['old'][:70]!r} -> {r['new']!r} ({why})")
    return 0


def main(argv: Optional[Sequence[str]] = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    sub = ap.add_subparsers(dest="cmd", required=True)
    p = sub.add_parser("copy", help="make the private copy of the tree")
    p.add_argument("--src", default=REPO)
    p.add_argument("--dest", required=True)
    p = sub.add_parser("map", help="run the suite once and record what each test depends on")
    p.add_argument("--copy", required=True)
    p.add_argument("--out", required=True)
    p.add_argument("--shards", type=int, default=6)
    p.add_argument("--src", default="app")
    p.add_argument("--timeout", type=float, default=3 * 3600)
    p.add_argument("--tests", nargs="*")
    p = sub.add_parser("gen", help="list mutation candidates")
    p.add_argument("--copy", required=True)
    p.add_argument("--repo", default=REPO)
    p.add_argument("--files", nargs="*")
    p.add_argument("--diff", help="mutate only lines added since this git revision")
    p.add_argument("--src", default="app")
    p.add_argument("--ops", default=",".join(OPERATORS))
    p.add_argument("--sample", type=int)
    p.add_argument("--per-file", type=int)
    p.add_argument("--seed", type=int, default=1)
    p.add_argument("--out", required=True)
    p = sub.add_parser("run", help="run mutants against the tests that depend on them")
    p.add_argument("--copy", required=True)
    p.add_argument("--map", required=True)
    p.add_argument("--mutants", required=True)
    p.add_argument("--out", required=True)
    p.add_argument("--arms", default="exec")
    p.add_argument("--jobs", type=int, default=4)
    p.add_argument("--max-files", type=int)
    p.add_argument("--timeout", type=float, default=ARM_TIMEOUT_S)
    p = sub.add_parser("report", help="summarize a run")
    p.add_argument("--out", required=True)
    args = ap.parse_args(argv)
    if args.cmd == "copy":
        make_copy(args.src, args.dest)
        print(json.dumps({"copy": args.dest, "tree_digest": tree_digest(args.dest)}))
        return 0
    return {"map": cmd_map, "gen": cmd_gen, "run": cmd_run, "report": cmd_report}[args.cmd](args)


if __name__ == "__main__":
    sys.exit(main())
