"""Advisory lint for model-written Python scripts (design/data-reuse-spec.md §7, H7).

Never blocks anything: ``file_write`` and ``job_start`` add a ``lint_hints``
key to a successful result.  Six rules, each a regex except ``nocache_loop``,
which is prefiltered by regex and then decided by an AST containment test on
the enclosing top-level block only (D-54, D-64), with an indentation-checked
regex fallback that skips lines inside triple-quoted strings (D-69).

A line, or the file header, carrying ``# ziya: lint-ok <rule>[,<rule>]``
suppresses that rule.  Each ``(conversation, path, rule)`` is reported at
most once per conversation (``surface_hints``).
"""
from __future__ import annotations

import ast
import bisect
import hashlib
import re
import threading
from collections import OrderedDict
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from typing import Dict, Iterable, List, Optional, Sequence, Set, Tuple


@dataclass(frozen=True)
class Rule:
    id: str
    pattern: re.Pattern
    message: str


RULES: Tuple[Rule, ...] = (
    Rule("nocache_loop", re.compile(r"\bnocache\s*=\s*True"),
         "nocache=True inside a time-slice loop: re-pull only the latest, unsettled slice; "
         "earlier slices can be cached."),
    Rule("config_from_source",
         re.compile(r"""open\(\s*[^)]*\.py['"]\s*\)\s*\.read\(\)\s*\.split\("""),
         "Config parsed from another script: entity_set_save once, pass '@name'."),
    Rule("retry_loop",
         re.compile(r"for\s+\w+\s+in\s+range\(\s*\d+\s*\)\s*:\s*\n\s*try\s*:\s*\n[^\n]*(?<![\w.])q\("),
         "Hand-written retry around q(): retry transient errors only and stop on permanent ones "
         "(auth, bad SQL)."),
    Rule("filter_after_load", re.compile(r"read_parquet\([^)]*\)[\s\S]{0,400}?\.isin\("),
         "Filter in analyze (WHERE … IN), not after loading."),
    Rule("groupby_apply_lambda",
         re.compile(r"\.groupby\([^)]*\)\s*(?:\[[^\]]*\]\s*)?\.apply\(\s*lambda"),
         "analyze does this in SQL without loading into pandas."),
    Rule("syspath_scrub",
         re.compile(r"sys\.path\[:\]\s*=\s*\[\s*\w+\s+for\s+\w+\s+in\s+sys\.path\s+if"),
         "Not needed under job_start: jobs get a clean environment (H6)."),
)
_RULES_BY_ID: Dict[str, Rule] = {r.id: r for r in RULES}
# A literal every match of the rule contains: a C-speed ``in`` test skips a
# rule (and the line index) on prefilter-negative text.
_NEEDLES: Dict[str, str] = {
    "nocache_loop": "nocache", "config_from_source": ".read()", "retry_loop": "range(",
    "filter_after_load": "read_parquet(", "groupby_apply_lambda": ".groupby(",
    "syspath_scrub": "sys.path[:]",
}

SCAN_CAP_BYTES = 512 * 1024
MAX_HINTS = 5
CONTEXT_LINES = 12
PRAGMA_RE = re.compile(r"#\s*ziya:\s*lint-ok\s+([\w,]+)")

BLOCK_AST_MAX = 64 * 1024          # larger blocks use the regex fallback
WHOLE_PARSE_MAX = 256 * 1024       # whole-file parse on a block SyntaxError
LRU_MAX = 256

_NOCACHE_FALLBACK_RE = re.compile(
    r"^([ \t]*)(?:for|while)\b[^\n]*:\s*\n((?:[^\n]*\n){0,11}?)([ \t]*)[^\n]*\bnocache\s*=\s*True",
    re.M)
_CONT_KEYWORDS = re.compile(r"(?:else|elif|except|finally)\b")

# (path, sha256(block)) -> tuple of 1-based block-relative lines that fire,
# or None when the block does not parse.
_BLOCK_CACHE: "OrderedDict[Tuple[str, str], Optional[Tuple[int, ...]]]" = OrderedDict()
_CACHE_LOCK = threading.Lock()
STATS = {"block_parses": 0, "cache_hits": 0, "whole_parses": 0, "regex_fallbacks": 0}


# ---------------------------------------------------------------------------
# path filter
# ---------------------------------------------------------------------------

def should_lint(path: str, project_root: Optional[str] = None) -> bool:
    """``*.py``, not under ``tests/``, not this module (D-19)."""
    if not path or not str(path).endswith(".py"):
        return False
    p = Path(str(path))
    if project_root and p.is_absolute():
        try:
            p = p.resolve().relative_to(Path(project_root).resolve())
        except (ValueError, OSError):
            pass
    parts = PurePosixPath(p.as_posix()).parts
    if "tests" in parts[:-1]:
        return False
    if tuple(parts[-3:]) == ("app", "utils", "script_lint.py"):
        return False
    return True


# ---------------------------------------------------------------------------
# string state (D-69)
# ---------------------------------------------------------------------------

_TOKEN_RE = re.compile(
    r'#[^\n]*'
    r'|"""|\'\'\''
    r'|"(?:\\.|[^"\\\n])*"?'
    r"|'(?:\\.|[^'\\\n])*'?")
_TRIPLE_END = {
    '"""': re.compile(r'[^\\"]*(?:(?:\\[\s\S]|"(?!""))[^\\"]*)*"""'),
    "'''": re.compile(r"[^\\']*(?:(?:\\[\s\S]|'(?!''))[^\\']*)*'''"),
}


def _line_starts(text: str) -> List[int]:
    starts = [0]
    find = text.find
    i = find("\n")
    while i != -1:
        starts.append(i + 1)
        i = find("\n", i + 1)
    return starts


def _split_lines(text: str, starts: List[int]) -> List[str]:
    """Lines split on \\n only, aligned with ``_line_starts``."""
    ends = starts[1:] + [len(text)]
    return [text[a:b] for a, b in zip(starts, ends)]


def string_state_scan(text: str, line_starts: Optional[List[int]] = None) -> bytearray:
    """Per line: 1 when the line *starts* inside a triple-quoted string.

    One linear pass: ``#`` comments and single-quoted strings (closed at
    end of line) outside strings are skipped, triple-quoted strings (any
    ``[rRbBuUfF]{0,2}`` prefix: the prefix does not change where they end)
    are spanned honouring backslash escapes.
    """
    starts = line_starts if line_starts is not None else _line_starts(text)
    flags = bytearray(len(starts))
    pos, n = 0, len(text)
    while pos < n:
        m = _TOKEN_RE.search(text, pos)
        if m is None:
            break
        tok = m.group(0)
        if tok in ('"""', "'''"):
            body_start = m.end()
            e = _TRIPLE_END[tok].match(text, body_start)
            close = e.end() if e else n
            # lines whose start offset lies in (opener, closer-end] start in-string
            lo = bisect.bisect_right(starts, m.start())
            hi = bisect.bisect_right(starts, close - 1) if e else len(starts)
            for li in range(lo, hi):
                flags[li] = 1
            pos = close
        else:
            pos = m.end() if m.end() > m.start() else m.start() + 1
    return flags


# ---------------------------------------------------------------------------
# nocache_loop
# ---------------------------------------------------------------------------

def _is_nocache_true(call: ast.Call) -> bool:
    for kw in call.keywords:
        if kw.arg == "nocache" and isinstance(kw.value, ast.Constant) and kw.value.value is True:
            return True
    return False


def _nocache_in_loop_lines(tree: ast.AST) -> Tuple[int, ...]:
    """Lines of ``nocache=True`` calls inside a For/AsyncFor/While body of
    the same function (the walk does not cross def / lambda / class)."""
    found: List[int] = []

    def visit(node: ast.AST, in_loop: bool) -> None:
        if isinstance(node, ast.Call) and in_loop and _is_nocache_true(node):
            found.append(node.lineno)
        if isinstance(node, (ast.For, ast.AsyncFor, ast.While)):
            for field, value in ast.iter_fields(node):
                kids = value if isinstance(value, list) else [value]
                for k in kids:
                    if isinstance(k, ast.AST):
                        visit(k, in_loop or field == "body")
            return
        reset = isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda, ast.ClassDef))
        for child in ast.iter_child_nodes(node):
            visit(child, False if reset else in_loop)

    visit(tree, False)
    return tuple(sorted(set(found)))


def _is_block_start(line: str, in_string: int) -> bool:
    if in_string or not line or line[0] in " \t\r\n#)]}":
        return False
    return not _CONT_KEYWORDS.match(line)


def _block_bounds(lines: Sequence[str], flags: bytearray, idx: int) -> Tuple[int, int]:
    """0-based [start, end) of the top-level block holding line ``idx``."""
    start = idx
    while start > 0 and not _is_block_start(lines[start], flags[start]):
        start -= 1
    end = idx + 1
    n = len(lines)
    while end < n and not _is_block_start(lines[end], flags[end]):
        end += 1
    return start, end


def _fallback_fires(lines: Sequence[str], starts: List[int], text: str,
                    flags: bytearray, hit: int) -> bool:
    """Indentation-checked regex for 0-based hit line ``hit``; lines flagged
    in-string do not count against the indentation check (D-69)."""
    STATS["regex_fallbacks"] += 1
    lo = max(0, hit - 13)
    for li in range(lo, hit):
        m = _NOCACHE_FALLBACK_RE.match(text, starts[li])
        if not m:
            continue
        end_line = bisect.bisect_right(starts, m.end() - 1) - 1
        if end_line != hit:
            continue
        g1, g3 = len(m.group(1)), len(m.group(3))
        if g3 <= g1:
            continue
        g2_first = bisect.bisect_right(starts, m.start(2)) - 1
        g2_last = bisect.bisect_right(starts, max(m.start(2), m.end(2) - 1)) - 1
        ok = True
        if m.end(2) > m.start(2):
            for gl in range(g2_first, g2_last + 1):
                if flags[gl]:
                    continue
                s = lines[gl]
                if not s.strip():
                    continue
                if len(s) - len(s.lstrip(" \t")) <= g1:
                    ok = False
                    break
        if ok:
            return True
    return False


def _cache_get(key):
    with _CACHE_LOCK:
        if key in _BLOCK_CACHE:
            _BLOCK_CACHE.move_to_end(key)
            STATS["cache_hits"] += 1
            return True, _BLOCK_CACHE[key]
    return False, None


def _cache_put(key, value) -> None:
    with _CACHE_LOCK:
        _BLOCK_CACHE[key] = value
        _BLOCK_CACHE.move_to_end(key)
        while len(_BLOCK_CACHE) > LRU_MAX:
            _BLOCK_CACHE.popitem(last=False)


def _nocache_hits(text: str, lines: Sequence[str], starts: List[int],
                  hit_lines: Iterable[int], path: str) -> List[int]:
    """1-based lines among ``hit_lines`` where nocache_loop fires."""
    flags = string_state_scan(text, starts)
    fired: List[int] = []
    blocks: Dict[Tuple[int, int], Optional[Tuple[int, ...]]] = {}
    whole: Optional[Tuple[int, ...]] = None
    whole_tried = False
    for hl in hit_lines:
        idx = hl - 1
        if flags[idx]:
            continue                       # the match itself is inside a string
        bounds = _block_bounds(lines, flags, idx)
        if bounds not in blocks:
            s, e = bounds
            block = "".join(lines[s:e])
            if len(block.encode("utf-8", "surrogatepass")) > BLOCK_AST_MAX:
                blocks[bounds] = None
            else:
                key = (path, hashlib.sha256(block.encode("utf-8", "surrogatepass")).hexdigest())
                hit, val = _cache_get(key)
                if not hit:
                    STATS["block_parses"] += 1
                    try:
                        val = _nocache_in_loop_lines(ast.parse(block))
                    except (SyntaxError, ValueError):
                        val = None
                    _cache_put(key, val)
                blocks[bounds] = val
        rel = blocks[bounds]
        if rel is not None:
            if (idx - bounds[0] + 1) in rel:
                fired.append(hl)
                break                      # first match per rule
            continue
        # block did not parse (or too large): whole file if small, else regex
        if not whole_tried and len(text) <= WHOLE_PARSE_MAX:
            whole_tried = True
            STATS["whole_parses"] += 1
            try:
                whole = _nocache_in_loop_lines(ast.parse(text))
            except (SyntaxError, ValueError):
                whole = None
        if whole is not None:
            if hl in whole:
                fired.append(hl)
                break
        elif _fallback_fires(lines, starts, text, flags, idx):
            fired.append(hl)
            break
    return fired


# ---------------------------------------------------------------------------
# public API
# ---------------------------------------------------------------------------

def _pragmas(lines: Sequence[str]) -> Tuple[Set[str], Dict[int, Set[str]]]:
    header: Set[str] = set()
    per_line: Dict[int, Set[str]] = {}
    in_header = True
    for i, line in enumerate(lines):
        s = line.strip()
        m = PRAGMA_RE.search(line) if "lint-ok" in line else None
        if m:
            ids = {x for x in m.group(1).split(",") if x}
            per_line[i + 1] = ids
            if in_header:
                header |= ids
        if in_header and s and not s.startswith("#"):
            in_header = False
    return header, per_line


def lint_python(text: str, *, region: Optional[Tuple[int, int]] = None,
                path: str = "") -> List[dict]:
    """Return ``[{id, line, message}]`` (first match per rule, <= MAX_HINTS).

    ``region`` = ``(first_line, last_line)`` (1-based) of changed text; only
    hits whose line is within it ±CONTEXT_LINES are considered.  ``path``
    only keys the per-block AST cache.
    """
    if not text:
        return []
    if len(text) > SCAN_CAP_BYTES:
        text = text[:SCAN_CAP_BYTES]
    if region is None and not any(n in text for n in _NEEDLES.values()):
        return []
    starts = _line_starts(text)
    nlines = len(starts)
    if region is not None:
        lo = max(1, int(region[0]) - CONTEXT_LINES)
        hi = min(nlines, int(region[1]) + CONTEXT_LINES)
        if lo > hi:
            return []
        # scan a window a little past hi so a multi-line match starting in it completes
        s_off = starts[lo - 1]
        tail = min(nlines, hi + 20)
        e_off = starts[tail] if tail < nlines else len(text)
    else:
        lo, hi, s_off, e_off = 1, nlines, 0, len(text)
    scan = text[s_off:e_off]
    first_line = lo

    def line_of(off_in_scan: int) -> int:
        return bisect.bisect_right(starts, s_off + off_in_scan) - 1 + 1

    lines: Optional[List[str]] = None
    header: Set[str] = set()
    per_line: Dict[int, Set[str]] = {}
    if "lint-ok" in text:
        lines = _split_lines(text, starts)
        header, per_line = _pragmas(lines)

    def suppressed(rule_id: str, l0: int, l1: int) -> bool:
        if rule_id in header:
            return True
        if per_line:
            for ln in range(l0, l1 + 1):
                if rule_id in per_line.get(ln, ()):
                    return True
        return False

    out: List[dict] = []
    for rule in RULES:
        if _NEEDLES[rule.id] not in scan:
            continue
        if rule.id == "nocache_loop":
            cands = []
            for m in rule.pattern.finditer(scan):
                ln = line_of(m.start())
                if first_line <= ln <= hi and not suppressed(rule.id, ln, ln):
                    cands.append(ln)
            if not cands:
                continue
            if lines is None:
                lines = _split_lines(text, starts)
            fired = _nocache_hits(text, lines, starts, cands, path)
            if fired:
                out.append({"id": rule.id, "line": fired[0], "message": rule.message})
            continue
        for m in rule.pattern.finditer(scan):
            ln = line_of(m.start())
            if ln > hi:
                break
            if ln < first_line:
                continue
            if suppressed(rule.id, ln, line_of(max(m.start(), m.end() - 1))):
                continue
            out.append({"id": rule.id, "line": ln, "message": rule.message})
            break
    out.sort(key=lambda h: h["line"])
    return out[:MAX_HINTS]


def format_hint(hint: dict) -> str:
    return f"[{hint['id']}] L{hint['line']}: {hint['message']}"


# (conversation_id, path, rule) already reported in this process.
_REPORTED: Set[Tuple[str, str, str]] = set()
_REPORTED_MAX = 100_000
_REPORTED_LOCK = threading.Lock()


def surface_hints(text: str, *, path: str, conversation_id: Optional[str],
                  region: Optional[Tuple[int, int]] = None) -> List[str]:
    """Formatted hints for a tool result, once per (conversation, path, rule).

    Without a conversation id nothing is deduplicated.  Never raises.
    """
    try:
        hints = lint_python(text, region=region, path=path)
    except Exception:  # noqa: BLE001 - advisory only, never blocks a write
        return []
    if not hints:
        return []
    if conversation_id:
        kept = []
        with _REPORTED_LOCK:
            if len(_REPORTED) > _REPORTED_MAX:
                _REPORTED.clear()
            for h in hints:
                key = (conversation_id, path, h["id"])
                if key in _REPORTED:
                    continue
                _REPORTED.add(key)
                kept.append(h)
        hints = kept
    return [format_hint(h) for h in hints]


def reset_for_tests() -> None:
    with _REPORTED_LOCK:
        _REPORTED.clear()
    with _CACHE_LOCK:
        _BLOCK_CACHE.clear()
    for k in STATS:
        STATS[k] = 0
