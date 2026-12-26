"""Apply one hunk from its own markers, at file lines its old side is aligned to.

The fuzzy paths of ``patch_apply`` decide where a hunk goes and then, when
the hunk's context does not match the file exactly, place its lines by
searching for single lines by content: the first line equal to a removed
line, the first line equal to the context line before an insertion.  A
low-information line (``try:``, a lone triple quote, ``continue``) occurs
more than once near any position, so those searches deleted the wrong line
or inserted outside the block the hunk had been matched to, and the hunk was
reported applied.

``apply_hunk_by_alignment`` maps every old-side line of the hunk (context
and removed) to a file line, in order, near the position the caller found:

* a removed line must be in the file, at its mapped line, as written;
* a context line may be stale (the file line in its slot differs) when the
  lines around it fix which slot that is;
* a blank context line the file does not have is skipped;
* file lines the hunk does not mention stay where they are.

Each run of added lines is then inserted at the one file position its
neighbours in the hunk give it, and removed lines are deleted at their
mapped lines.  When the mapping is not determined (a removed line is not
there, an insertion point lies among file lines the hunk does not mention,
too little of the hunk matches) the function returns ``None`` and changes
nothing; the caller decides what to do next.

When every matched line of the hunk is indented differently from the file by
the same amount (a diff written against a copy indented one level less),
the added lines are shifted by that amount.
"""
import difflib
from typing import Any, Callable, Dict, Iterable, List, Optional, Tuple

# File lines either side of the caller's position that the aligned mapping may use.
SLACK = 5
# Share of the hunk's non-blank old lines that must be in the file as written.
MIN_EXACT = 0.6


def hunk_ops(hunk: Dict[str, Any]) -> Optional[List[Tuple[str, str]]]:
    """``[(marker, text)]`` of the hunk body, marker one of ``' '``, ``'-'``,
    ``'+'``; None when the body does not account for ``old_block`` and
    ``new_lines`` (a hunk another step rewrote)."""
    ops: List[Tuple[str, str]] = []
    for raw in hunk.get('lines') or []:
        if raw.startswith('\\'):
            continue
        marker = raw[:1]
        if marker in ('+', '-', ' '):
            ops.append((marker, raw[1:].rstrip('\r\n')))
        elif raw.strip() == '':
            ops.append((' ', ''))
        else:
            return None
    if sum(1 for m, _t in ops if m != '+') != len(hunk.get('old_block') or []):
        return None
    if sum(1 for m, _t in ops if m != '-') != len(hunk.get('new_lines') or []):
        return None
    return ops


def _lead(text: str) -> str:
    return text[:len(text) - len(text.lstrip())]


def _positional(old_norm: List[str], removed: List[bool], file_norm: Callable[[int], str],
                n_file: int, position: int) -> Optional[List[Optional[int]]]:
    """Old line i at file line position + i.  Refused when a line that does
    not match its slot is in the file a few lines away: the file then has a
    line more or fewer than the hunk, and slots after it are shifted."""
    n = len(old_norm)
    if position < 0 or position + n > n_file:
        return None
    for i in range(n):
        if old_norm[i] == file_norm(position + i):
            continue
        if removed[i]:
            return None
        if not old_norm[i]:
            return None               # a blank line against a line of text: shifted
        lo, hi = max(0, position + i - SLACK), min(n_file, position + i + SLACK + 1)
        if any(file_norm(j) == old_norm[i] for j in range(lo, hi)):
            return None
    return [position + i for i in range(n)]


def _aligned(old_norm: List[str], removed: List[bool], file_norm: Callable[[int], str],
             n_file: int, position: int) -> Optional[List[Optional[int]]]:
    """Old lines mapped by longest common runs with the file near ``position``."""
    n = len(old_norm)
    lo = max(0, position - SLACK)
    hi = min(n_file, position + n + SLACK)
    window = [file_norm(j) for j in range(lo, hi)]
    blocks = [b for b in difflib.SequenceMatcher(None, old_norm, window, autojunk=False)
              .get_matching_blocks() if b.size]
    if not blocks:
        return None
    mapping: List[Optional[int]] = [None] * n
    decided = [False] * n
    for b in blocks:
        for k in range(b.size):
            mapping[b.a + k] = lo + b.b + k
            decided[b.a + k] = True

    def fill(a0: int, a1: int, f0: Optional[int], f1: Optional[int]) -> bool:
        """Old lines [a0, a1) against file lines [f0, f1) between two runs
        (an open end is None)."""
        k = a1 - a0
        if k == 0:
            return True
        if any(removed[a0:a1]):
            return False
        if f0 is None:                         # above the first run
            f0 = f1 - k
        elif f1 is None:                       # below the last run
            f1 = f0 + k
        m = f1 - f0
        if m == k and f0 >= 0 and f1 <= n_file:
            for j in range(k):
                mapping[a0 + j] = f0 + j       # stale context, in its slot
            return True
        if (m == 0 or f0 < 0 or f1 > n_file) and not any(old_norm[a0:a1]):
            return True                        # blank context the file does not have
        return False

    first, last = blocks[0], blocks[-1]
    if not fill(0, first.a, None, lo + first.b):
        return None
    for prev, nxt in zip(blocks, blocks[1:]):
        if not fill(prev.a + prev.size, nxt.a, lo + prev.b + prev.size, lo + nxt.b):
            return None
    if not fill(last.a + last.size, n, lo + last.b + last.size, None):
        return None
    return mapping


def apply_hunk_by_alignment(file_lines: List[str], hunk: Dict[str, Any], position: int,
                            normalize: Callable[[str], str], ending: str = '\n',
                            reindent: bool = True) -> Optional[List[str]]:
    """The file with ``hunk`` applied near ``position``, or None (see module doc)."""
    ops = hunk_ops(hunk)
    if not ops:
        return None
    old = [(t, m == '-') for m, t in ops if m != '+']
    if not old or not any(m == '+' or m == '-' for m, _t in ops):
        return None
    old_norm = [normalize(t) for t, _r in old]
    removed = [r for _t, r in old]
    n_file = len(file_lines)
    cache: Dict[int, str] = {}

    def file_norm(j: int) -> str:
        if j not in cache:
            cache[j] = normalize(file_lines[j])
        return cache[j]

    mapping = _positional(old_norm, removed, file_norm, n_file, position)
    if mapping is None:
        mapping = _aligned(old_norm, removed, file_norm, n_file, position)
    if mapping is None:
        return None
    exact = [m is not None and file_norm(m) == old_norm[i] for i, m in enumerate(mapping)]
    if any(r and not e for r, e in zip(removed, exact)):
        return None
    wanted = [i for i in range(len(old)) if old_norm[i]]
    hit = [i for i in wanted if exact[i]]
    if not hit or len(hit) < MIN_EXACT * len(wanted):
        return None

    # Where each run of added lines goes.
    inserts: Dict[int, List[str]] = {}
    i = 0                                       # old lines consumed
    run: List[str] = []

    def place() -> bool:
        before = next((j for j in range(i - 1, -1, -1) if mapping[j] is not None), None)
        after = next((j for j in range(i, len(old)) if mapping[j] is not None), None)
        a = mapping[before] + 1 if before is not None else None
        b = mapping[after] if after is not None else None
        if a is None and b is None:
            return False
        if a is not None and b is not None and a != b:
            # File lines the hunk does not mention lie between the two
            # neighbours.  The side to take is known only when exactly one
            # neighbour is the line directly beside the run, as written.
            # Added lines written directly below removed lines replace them.
            near_a = before == i - 1 and exact[before]
            near_b = after == i and exact[after]
            if near_a and removed[before]:
                at = a
            elif near_a == near_b:
                return False
            else:
                at = a if near_a else b
        else:
            at = a if a is not None else b
        inserts.setdefault(at, []).extend(run)
        return True

    for marker, text in ops:
        if marker == '+':
            run.append(text)
            continue
        if run:
            if not place():
                return None
            run = []
        i += 1
    if run and not place():
        return None

    shift = None
    if reindent:
        shift = usable_shift(
            indent_shift((t, file_lines[m]) for (t, _r), m, ok in zip(old, mapping, exact) if ok),
            [t for m, t in ops if m == '+'])
    deleted = {mapping[j] for j in range(len(old)) if removed[j]}
    out: List[str] = []
    for f in range(n_file + 1):
        for text in inserts.get(f, ()):
            out.append(shift_line(text, shift) + ending)
        if f < n_file and f not in deleted:
            out.append(file_lines[f])
    return out


def indent_shift(pairs: Iterable[Tuple[str, str]]) -> Optional[Tuple[str, str]]:
    """``('add', ws)`` or ``('cut', ws)`` when every pair (hunk line, the file
    line it matched) of non-blank lines differs by the same leading
    whitespace, two pairs at least; None otherwise."""
    extras = set()
    count = 0
    for text, file_line in pairs:
        if not text.strip():
            continue
        count += 1
        d, f = _lead(text), _lead(file_line)
        if f == d:
            extras.add(('same', ''))
        elif f.startswith(d):
            extras.add(('add', f[len(d):]))
        elif d.startswith(f):
            extras.add(('cut', d[len(f):]))
        else:
            return None
        if len(extras) > 1:
            return None
    if count < 2 or not extras:
        return None
    kind, ws = next(iter(extras))
    return None if kind == 'same' else (kind, ws)


def usable_shift(shift: Optional[Tuple[str, str]], added: Iterable[str]) -> Optional[Tuple[str, str]]:
    """``shift``, or None when it cuts more indentation than an added line has."""
    if shift and shift[0] == 'cut' and any(t.strip() and not t.startswith(shift[1]) for t in added):
        return None
    return shift


def shift_line(text: str, shift: Optional[Tuple[str, str]]) -> str:
    if shift is None or not text.strip():
        return text
    kind, ws = shift
    if kind == 'add':
        return ws + text
    return text[len(ws):] if text.startswith(ws) else text
