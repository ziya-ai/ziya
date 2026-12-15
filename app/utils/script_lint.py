"""Advisory lint for model-written Python scripts (design/data-reuse-spec.md §7, H7).

Never blocks anything: ``file_write`` and ``job_start`` add a ``lint_hints``
key to a successful result.  Six rules.  Four are a regex.  ``nocache_loop``
and ``retry_loop`` are prefiltered by regex and then decided on an AST, of
as little code as decides them (D-54, D-64): the enclosing top-level block
for ``nocache_loop``, the one loop statement that holds the ``try`` for
``retry_loop``.  ``nocache_loop`` also has an indentation-checked regex
fallback that skips lines inside triple-quoted strings (D-69), for a block
that does not parse; ``retry_loop`` has none, so such a loop gets no hint.

No rule is keyed on one library's function names.  ``nocache_loop`` matches
the usual spellings of "do not use the cache" as a literal keyword argument
(``nocache=True``, ``use_cache=False``, ``force_refresh=True`` ...).
``retry_loop`` matches the shape of a retry, whatever is called: success
leaves the loop, and a handler that catches every exception, without
looking at it, lets the loop go round again.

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
import warnings
from collections import OrderedDict
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from typing import Callable, Dict, Iterable, List, Optional, Sequence, Set, Tuple


@dataclass(frozen=True)
class Rule:
    id: str
    pattern: re.Pattern
    message: str


# Keyword names that switch a cache off for one call when passed True, and
# when passed False.  One definition for the text prefilter, the AST test
# and the regex fallback.  ``refresh`` and ``force`` alone are left out:
# they more often mean something else (an index refresh, an overwrite).
_OFF_IF_TRUE = (r"(?:no_?cache|(?:bypass|skip|ignore|disable)_cache"
                r"|force_(?:refresh|reload|download|refetch))")
_OFF_IF_FALSE = (r"(?:cache|cached|use_(?:query_)?cache|use_cached(?:_results?)?"
                 r"|(?:from|read|allow)_cache)")
_CACHE_BYPASS = rf"\b(?:{_OFF_IF_TRUE}\s*=\s*True|{_OFF_IF_FALSE}\s*=\s*False)\b"
_KW_OFF_IF_TRUE = re.compile(_OFF_IF_TRUE + r"\Z")
_KW_OFF_IF_FALSE = re.compile(_OFF_IF_FALSE + r"\Z")

RULES: Tuple[Rule, ...] = (
    Rule("nocache_loop", re.compile(_CACHE_BYPASS),
         "Cache switched off on every pass of a loop: if earlier passes cannot change, "
         "bypass the cache only for the pass that still can (the newest window) and let "
         "the rest use it."),
    Rule("config_from_source",
         re.compile(r"""open\(\s*[^)]*\.py['"]\s*\)\s*\.read\(\)\s*\.split\("""),
         "Config parsed from another script: entity_set_save once, pass '@name'."),
    # Prefilter: an ``except`` that catches everything.  Whether it sits in a
    # retry is decided on the AST (``_blanket_retry_lines``).
    Rule("retry_loop",
         re.compile(r"^[ \t]*except(?:[ \t]+[^\n:]*\b(?:Exception|BaseException)\b[^\n:]*)?[ \t]*:",
                    re.M),
         "Retry loop that catches every exception: retry transient errors only (timeout, "
         "throttling, connection) and stop on permanent ones (auth, bad request)."),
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
# Literals of which every match of the rule contains at least one: a C-speed
# ``in`` test skips a rule (and the line index) on prefilter-negative text.
_NEEDLES: Dict[str, Tuple[str, ...]] = {
    "nocache_loop": ("cache", "force_"), "config_from_source": (".read()",),
    "retry_loop": ("except",), "filter_after_load": ("read_parquet(",),
    "groupby_apply_lambda": (".groupby(",), "syspath_scrub": ("sys.path[:]",),
}

SCAN_CAP_BYTES = 512 * 1024
MAX_HINTS = 5
CONTEXT_LINES = 12
PRAGMA_RE = re.compile(r"#\s*ziya:\s*lint-ok\s+([\w,]+)")

BLOCK_AST_MAX = 64 * 1024          # larger blocks use the regex fallback
WHOLE_PARSE_MAX = 256 * 1024       # whole-file parse on a block SyntaxError
LRU_MAX = 256
# Bytes of loops retry_loop may parse in one call.  It parses one loop per
# blanket ``except`` that sits directly in one, which is normally a few
# hundred bytes in a file; the budget bounds a file made of such loops.
# Hits past the budget get no hint.
RETRY_PARSE_BUDGET = 256 * 1024

# ``ast.parse`` reports a linted script's own problems (an invalid escape
# sequence) as a SyntaxWarning, which the server would print.  The lint
# parses under this file name and warnings attributed to it are ignored;
# the filter matches no other module.
PARSE_FILENAME = "<ziya-script-lint>"


def install_parse_warning_filter() -> None:
    warnings.filterwarnings("ignore", category=SyntaxWarning, module=re.escape(PARSE_FILENAME))


install_parse_warning_filter()

_NOCACHE_FALLBACK_RE = re.compile(
    r"^([ \t]*)(?:for|while)\b[^\n]*:\s*\n((?:[^\n]*\n){0,11}?)([ \t]*)[^\n]*" + _CACHE_BYPASS,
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

def _bypass_keyword_lines(call: ast.Call) -> List[int]:
    """Lines of the keywords of ``call`` that switch a cache off with a
    literal: ``nocache=True``, ``use_cache=False`` and the other spellings of
    ``_OFF_IF_TRUE`` / ``_OFF_IF_FALSE``.  The keyword's own line, so a call
    spread over several lines is reported where the prefilter matched."""
    out: List[int] = []
    for kw in call.keywords:
        if not kw.arg or not isinstance(kw.value, ast.Constant):
            continue
        value = kw.value.value
        if (value is True and _KW_OFF_IF_TRUE.match(kw.arg)) or (
                value is False and _KW_OFF_IF_FALSE.match(kw.arg)):
            out.append(getattr(kw, "lineno", call.lineno))
    return out


def _nocache_in_loop_lines(tree: ast.AST) -> Tuple[int, ...]:
    """Lines of cache-bypass keywords of calls inside a For/AsyncFor/While
    body of the same function (the walk does not cross def / lambda / class)."""
    found: List[int] = []

    def visit(node: ast.AST, in_loop: bool) -> None:
        if isinstance(node, ast.Call) and in_loop:
            found.extend(_bypass_keyword_lines(node))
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


# ---------------------------------------------------------------------------
# retry_loop
# ---------------------------------------------------------------------------

_BLANKET = frozenset({"Exception", "BaseException"})
_SCOPES = (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda, ast.ClassDef)
_LEAVES = (ast.Break, ast.Return)


def _walk_scope(node: ast.AST) -> Iterable[ast.AST]:
    """Descendants of ``node`` without entering a nested def / lambda / class."""
    stack = list(ast.iter_child_nodes(node))
    while stack:
        n = stack.pop()
        yield n
        if not isinstance(n, _SCOPES):
            stack.extend(ast.iter_child_nodes(n))


def _is_blanket(handler: ast.ExceptHandler) -> bool:
    """``except:``, ``except Exception`` or ``except BaseException``, alone
    or in a tuple."""
    t = handler.type
    if t is None:
        return True
    names = t.elts if isinstance(t, ast.Tuple) else [t]
    return any(isinstance(n, ast.Name) and n.id in _BLANKET for n in names)


def _counts_attempts(it: ast.AST) -> bool:
    """A ``for`` over ``range(...)`` or over a literal list of numbers
    (delays).  A loop over data is a loop over items, not over attempts."""
    if isinstance(it, ast.Call):
        return isinstance(it.func, ast.Name) and it.func.id == "range"
    if isinstance(it, (ast.Tuple, ast.List)):
        return bool(it.elts) and all(
            isinstance(e, ast.Constant) and isinstance(e.value, (int, float))
            and not isinstance(e.value, bool) for e in it.elts)
    return False


def _handler_discriminates(handler: ast.ExceptHandler) -> bool:
    """The handler looks at the exception and gives up on some: an ``if``
    that raises, returns or breaks, and whose test names the bound exception
    or a value derived from it (``msg = str(e)`` ... ``if "429" not in msg``).

    An ``if`` on something else, such as the attempt number, does not count:
    that handler still retries a permanent error.
    """
    if not handler.name:
        return False
    nodes = list(_walk_scope(handler))
    derived: Set[str] = {handler.name}

    def mentions(expr: ast.AST) -> bool:
        return any(isinstance(n, ast.Name) and n.id in derived for n in ast.walk(expr))

    assigns = [n for n in nodes
               if isinstance(n, (ast.Assign, ast.AnnAssign, ast.AugAssign, ast.NamedExpr))]
    changed = True
    while changed:                      # to a fixed point: the walk is not in source order
        changed = False
        for a in assigns:
            if a.value is None or not mentions(a.value):
                continue
            for target in (a.targets if isinstance(a, ast.Assign) else [a.target]):
                for n in ast.walk(target):
                    if isinstance(n, ast.Name) and n.id not in derived:
                        derived.add(n.id)
                        changed = True
    return any(
        isinstance(node, ast.If) and mentions(node.test)
        and any(isinstance(n, (ast.Raise,) + _LEAVES) for n in ast.walk(node))
        for node in nodes)


def _blanket_retry_lines(tree: ast.AST) -> Tuple[int, ...]:
    """Lines of blanket ``except`` handlers that make a loop a retry.

    A retry is recognised by its shape, not by what it calls:

    * the loop counts attempts (``for … in range(…)``, a literal list of
      delays) or is a ``while``;
    * success leaves the loop: the ``try`` body (or its ``else``) ends in
      ``break`` / ``return``, or the handler ends in ``continue`` and a
      ``break`` / ``return`` follows the ``try`` in the loop body;
    * the handler lets the loop go round again (it does not end in
      ``raise`` / ``return`` / ``break``) and does not discriminate
      (``_handler_discriminates``).

    A loop that skips bad items, a service loop that must stay up and a
    "first candidate that works" loop do not have this shape.
    """
    found: List[int] = []
    for loop in ast.walk(tree):
        if isinstance(loop, (ast.For, ast.AsyncFor)):
            if not _counts_attempts(loop.iter):
                continue
        elif not isinstance(loop, ast.While):
            continue
        body = loop.body
        for i, st in enumerate(body):
            if not isinstance(st, ast.Try):
                continue
            success_leaves = (bool(st.body) and isinstance(st.body[-1], _LEAVES)) or (
                bool(st.orelse) and isinstance(st.orelse[-1], _LEAVES))
            leaves_after = any(isinstance(x, _LEAVES) for x in body[i + 1:])
            for h in st.handlers:
                if not h.body or not _is_blanket(h):
                    continue
                last = h.body[-1]
                if isinstance(last, (ast.Raise,) + _LEAVES):
                    continue                    # the handler gives up
                if not (success_leaves or (leaves_after and isinstance(last, ast.Continue))):
                    continue                    # success does not leave the loop
                if _handler_discriminates(h):
                    continue
                found.append(h.lineno)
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


# Candidate searches.  The two rule patterns begin with an alternation and
# with a line anchor, so the regex engine has no literal to skip along on
# and tests every position; on ordinary code, where "cache" and "except"
# are everywhere, that was most of the lint's cost.  These find the same
# offsets by searching for a literal first (pinned equal to the patterns in
# tests/test_script_lint.py).

_BOOL_VALUE_RE = re.compile(r"=\s*(True|False)\b")
_EXCEPT_RE = re.compile(r"except(?:[ \t]+[^\n:]*\b(?:Exception|BaseException)\b[^\n:]*)?[ \t]*:")


def _bypass_offsets(scan: str) -> List[int]:
    """Offsets of the keyword names that the ``nocache_loop`` pattern matches:
    find ``= True`` / ``= False``, then read the name before it backwards."""
    out: List[int] = []
    for m in _BOOL_VALUE_RE.finditer(scan):
        b = m.start()
        while b > 0 and scan[b - 1].isspace():
            b -= 1
        a = b
        while a > 0 and (scan[a - 1].isalnum() or scan[a - 1] == "_"):
            a -= 1
        if a == b:
            continue                        # ``==``, ``!=``, ``:=``: no name before the ``=``
        names = _KW_OFF_IF_TRUE if m.group(1) == "True" else _KW_OFF_IF_FALSE
        if names.match(scan, a, b):
            out.append(a)
    return out


def _blanket_except_offsets(scan: str) -> List[int]:
    """Offsets of the lines that the ``retry_loop`` pattern matches: find a
    blanket ``except`` clause, keep it when only indentation precedes it."""
    out: List[int] = []
    for m in _EXCEPT_RE.finditer(scan):
        b = m.start()
        while b > 0 and scan[b - 1] in " \t":
            b -= 1
        if b == 0 or scan[b - 1] == "\n":
            out.append(b)
    return out


_LOOP_HEAD_RE = re.compile(r"(?:async[ \t]+)?(?:for|while)\b")
_TRY_HEAD_RE = re.compile(r"try[ \t]*:")
_LOOP_SCAN_MAX = 400


def _indent_of(line: str) -> int:
    return len(line) - len(line.lstrip(" \t"))


def _loop_bounds(lines: Sequence[str], flags: bytearray, idx: int) -> Optional[Tuple[int, int]]:
    """0-based [start, end) of the ``for`` / ``while`` statement whose body
    directly holds the ``try`` of the ``except`` on line ``idx``; ``None``
    when there is none, and the ``except`` then cannot be a retry.

    Read off the indentation: up to the ``try`` at the same indent, up to
    the first shallower line, which must open a loop, then down to the first
    line no deeper than that loop.  A blanket ``except`` is common and few
    sit in a loop like this, so most hits end here with no parse, and those
    that go on parse one loop, not the function or class around it.
    Unusual layout can fool this; that costs a hint, never a wrong one,
    because the AST of the loop decides.
    """
    ind = _indent_of(lines[idx])
    head = -1
    seen_try = False
    for j in range(idx - 1, max(-1, idx - 1 - _LOOP_SCAN_MAX), -1):
        body = lines[j].strip()
        if flags[j] or not body or body[0] == "#":
            continue
        k = _indent_of(lines[j])
        if not seen_try:
            if k == ind and _TRY_HEAD_RE.match(body):
                seen_try = True
            elif k < ind:
                return None                 # no try at this indent above the except
        elif k < ind:
            if not _LOOP_HEAD_RE.match(body):
                return None                 # the try sits in something that is not a loop
            head = j
            break
    if head < 0:
        return None
    loop_ind = _indent_of(lines[head])
    end, n = idx + 1, len(lines)
    while end < n:
        body = lines[end].strip()
        # A blank line, a comment, the inside of a string and a closing
        # bracket do not end a statement, whatever their indentation.
        ends_it = not (flags[end] or not body or body[0] in "#)]}")
        if ends_it and _indent_of(lines[end]) <= loop_ind:
            break
        end += 1
    return head, end


@dataclass(frozen=True)
class _AstRule:
    """How a rule decided on the AST is evaluated (``_ast_hits``)."""
    finder: Callable[[ast.AST], Tuple[int, ...]]      # parsed code -> its 1-based lines that fire
    # (lines, flags, idx) -> 0-based [start, end) of the code to parse for a
    # hit on line idx, or None when that hit cannot fire.
    bounds: Callable[..., Optional[Tuple[int, int]]] = _block_bounds
    whole_file: bool = False                          # code that does not parse: parse the whole file
    fallback: Optional[Callable[..., bool]] = None    # ... and failing that, this regex test
    parse_budget: Optional[int] = None                # bytes parsed per call; None = no limit
    # text -> offsets of the hits; None = every match of the rule's pattern
    offsets: Optional[Callable[[str], List[int]]] = None


_AST_RULES: Dict[str, _AstRule] = {
    # The top-level block: the loop and the call inside it can be far apart.
    "nocache_loop": _AstRule(_nocache_in_loop_lines, whole_file=True, fallback=_fallback_fires,
                             offsets=_bypass_offsets),
    # The loop statement alone: everything that makes a retry is inside it.
    "retry_loop": _AstRule(_blanket_retry_lines, bounds=_loop_bounds,
                           parse_budget=RETRY_PARSE_BUDGET, offsets=_blanket_except_offsets),
}


def _ast_hits(text: str, lines: Sequence[str], starts: List[int],
              hit_lines: Iterable[int], path: str, rule_id: str, spec: _AstRule) -> List[int]:
    """1-based lines among ``hit_lines`` where the AST rule ``rule_id`` fires.

    ``spec.bounds`` names the code to parse for a hit; it is parsed once per
    rule and content (``_BLOCK_CACHE``).  Code that does not parse, or is
    over ``BLOCK_AST_MAX``, is decided by a parse of the whole file when
    ``spec.whole_file`` and the file is small enough, else by
    ``spec.fallback``; with neither, the hit is dropped.
    ``spec.parse_budget`` bounds the bytes parsed in one call (cached code
    costs nothing); hits past it are dropped.
    """
    flags = string_state_scan(text, starts)
    fired: List[int] = []
    blocks: Dict[Tuple[int, int], Optional[Tuple[int, ...]]] = {}
    whole: Optional[Tuple[int, ...]] = None
    whole_tried = False
    budget = spec.parse_budget
    spent = 0
    for hl in hit_lines:
        idx = hl - 1
        if flags[idx]:
            continue                       # the match itself is inside a string
        bounds = spec.bounds(lines, flags, idx)
        if bounds is None:
            continue                       # cannot fire: no parse
        if bounds not in blocks:
            s, e = bounds
            block = "".join(lines[s:e])
            # An indented statement is parsed as the body of an ``if``; the
            # lines the finder reports are then one too high.
            shift = 1 if block[:1] in (" ", "\t") else 0
            if shift:
                block = "if 1:\n" + block
            raw = block.encode("utf-8", "surrogatepass")
            if len(raw) > BLOCK_AST_MAX:
                blocks[bounds] = None
            else:
                key = (path, rule_id, hashlib.sha256(raw).hexdigest())
                hit, val = _cache_get(key)
                if not hit:
                    if budget is not None and spent + len(raw) > budget:
                        break              # out of budget: the remaining hits get no hint
                    spent += len(raw)
                    STATS["block_parses"] += 1
                    try:
                        found = spec.finder(ast.parse(block, filename=PARSE_FILENAME))
                        val = tuple(ln - shift for ln in found)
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
        # the code did not parse (or is too large): whole file if small, else regex
        if spec.whole_file and not whole_tried and len(text) <= WHOLE_PARSE_MAX:
            whole_tried = True
            STATS["whole_parses"] += 1
            try:
                whole = spec.finder(ast.parse(text, filename=PARSE_FILENAME))
            except (SyntaxError, ValueError):
                whole = None
        if whole is not None:
            if hl in whole:
                fired.append(hl)
                break
        elif spec.fallback is not None and spec.fallback(lines, starts, text, flags, idx):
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
    if region is None and not any(n in text for ns in _NEEDLES.values() for n in ns):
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
        if not any(n in scan for n in _NEEDLES[rule.id]):
            continue
        if rule.id in _AST_RULES:
            spec = _AST_RULES[rule.id]
            offs = spec.offsets(scan) if spec.offsets else (
                m.start() for m in rule.pattern.finditer(scan))
            cands = []
            for off in offs:
                ln = line_of(off)
                if first_line <= ln <= hi and not suppressed(rule.id, ln, ln):
                    cands.append(ln)
            if not cands:
                continue
            if lines is None:
                lines = _split_lines(text, starts)
            fired = _ast_hits(text, lines, starts, cands, path, rule.id, spec)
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
