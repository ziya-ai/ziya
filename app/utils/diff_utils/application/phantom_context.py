"""Hunks whose old side has a blank context line the file does not have.

Models writing a diff sometimes emit a whitespace-only context line that is
not in the file (typically between a removed block and the next context
line, or at the end of the hunk).  The hunk's old side is then one line
longer than the text it describes.  Every window comparison in the applier
is between ``len(old_block)`` file lines and ``old_block``, so such a hunk
is compared one line out of step from the phantom line on, and when the
hunk spans the whole file there is no window at all: the old side is longer
than the file and no position is ever scored (ratio 0.0, "all hunks
failed").

``reconcile_phantom_blank_context`` finds the position where the old side
matches the file line for line once such blank context lines are left out,
and rewrites the hunk to say what it means.  The phantom lines leave
``old_block``.  One that stands next to an added line is a blank line of the
added text written with a context prefix (or none): it becomes an addition,
so the new side is applied as written.  Any other is context the file never
had; it leaves ``new_lines`` as well, because a context line never changes
the file.

Only whitespace-only CONTEXT lines can be left out.  A removed line, or a
context line with content, that the file lacks is a real mismatch and is
left to the fuzzy matcher and its refusals.
"""
from typing import Any, Callable, Dict, List, Optional, Tuple


def _context_flags(hunk: Dict[str, Any]) -> Optional[Tuple[List[bool], List[int]]]:
    """For each ``old_block`` line, whether it is a context line, and its
    index in the hunk's raw lines; None when the raw lines do not account
    for ``old_block`` one for one."""
    old_block = hunk.get('old_block') or []
    flags: List[bool] = []
    raw_index: List[int] = []
    for n, raw in enumerate(hunk.get('lines') or []):
        if raw.startswith('+') or raw.startswith('\\'):
            continue
        flags.append(not raw.startswith('-'))
        raw_index.append(n)
    if len(flags) != len(old_block):
        return None
    return flags, raw_index


def _borders_addition(raw_lines: List[str], n: int, dropped_raw: set) -> bool:
    """Whether raw line ``n`` stands next to an added line, looking past
    other dropped lines and ``\\`` markers."""
    for step in (-1, 1):
        k = n + step
        while 0 <= k < len(raw_lines) and (k in dropped_raw or raw_lines[k].startswith('\\')):
            k += step
        if 0 <= k < len(raw_lines) and raw_lines[k].startswith('+'):
            return True
    return False


def _align(old_norm: List[str], is_context: List[bool], file_norm: List[str],
           start: int, old_raw: List[str], file_raw: List[str]) -> Optional[List[int]]:
    """Indices of ``old_norm`` to leave out so the rest equals the file lines
    from ``start`` on; None when no such choice exists.  Only blank context
    lines may be left out.  Where a run of blank lines offers a choice, the
    lines left out are those whose exact text the file's run does not have
    (a context line of four spaces against an empty file line), then the
    later ones."""
    skipped: List[int] = []
    i, j = 0, start
    n_old, n_file = len(old_norm), len(file_norm)
    while i < n_old:
        if old_norm[i] != '':
            if j >= n_file or file_norm[j] != old_norm[i]:
                return None
            i += 1
            j += 1
            continue
        # A run of blank old lines against the run of blank file lines here.
        run_end = i
        while run_end < n_old and old_norm[run_end] == '':
            run_end += 1
        run_len = run_end - i
        have = 0
        while have < run_len and j + have < n_file and file_norm[j + have] == '':
            have += 1
        need = run_len - have
        if need:
            droppable = [k for k in range(i, run_end) if is_context[k]]
            if len(droppable) < need:
                return None
            present = {file_raw[j + k] for k in range(have)}
            droppable.sort(key=lambda k: (old_raw[k] in present, -k))
            skipped.extend(sorted(droppable[:need]))
        i = run_end
        j += have
    return skipped


def reconcile_phantom_blank_context(
    hunk: Dict[str, Any],
    file_lines: List[str],
    expected_pos: int,
    normalize: Callable[[str], str],
) -> Optional[int]:
    """Position of ``hunk`` in ``file_lines`` when its old side matches only
    with blank context lines left out, rewriting the hunk accordingly.

    Returns None, and changes nothing, when: the old side has no blank
    context line; it matches somewhere as it is (a drifted hunk, which the
    caller already handles); no position matches; or several do with equally
    few lines left out and none of them is ``expected_pos``.
    """
    old_block = hunk.get('old_block') or []
    new_lines = hunk.get('new_lines') or []
    is_addition = hunk.get('new_lines_is_addition') or []
    if not old_block or len(is_addition) != len(new_lines):
        return None
    flags = _context_flags(hunk)
    if flags is None:
        return None
    is_context, raw_index = flags
    old_norm = [normalize(line) for line in old_block]
    if not any(n == '' and c for n, c in zip(old_norm, is_context)):
        return None
    # Something other than blank lines must anchor the match.
    if not any(old_norm):
        return None
    if sum(1 for a in is_addition if not a) != sum(1 for c in is_context if c):
        return None

    file_norm = [normalize(line) for line in file_lines]
    file_raw = [line.rstrip('\r\n') for line in file_lines]
    old_raw = [line.rstrip('\r\n') for line in old_block]
    candidates: List[Tuple[int, List[int]]] = []
    first = old_norm[0]
    for pos in range(len(file_norm) + 1):
        # Cheap reject: a non-blank first line must be at pos.
        if first != '' and (pos >= len(file_norm) or file_norm[pos] != first):
            continue
        skipped = _align(old_norm, is_context, file_norm, pos, old_raw, file_raw)
        if skipped is None:
            continue
        if not skipped:
            return None          # matches as written: not this module's case
        candidates.append((pos, skipped))
    if not candidates:
        return None
    # The reading that leaves out the fewest lines; a later start can always
    # be had by also leaving out a leading blank line.
    fewest = min(len(sk) for _pos, sk in candidates)
    candidates = [c for c in candidates if len(c[1]) == fewest]
    if len(candidates) > 1:
        at_expected = [c for c in candidates if c[0] == expected_pos]
        if len(at_expected) != 1:
            return None
        candidates = at_expected
    pos, skipped = candidates[0]

    # The c-th context line of old_block is the c-th non-addition of new_lines.
    # A phantom line next to an added line is part of the text being added,
    # written with the wrong prefix: it becomes an addition.  Any other is
    # context the file never had, and context does not change a file: it
    # leaves the new side too.
    drop = set(skipped)
    raw_lines = hunk.get('lines') or []
    dropped_raw = {raw_index[idx] for idx in drop}
    promote, discard = set(), set()
    ordinal = 0
    for idx, ctx in enumerate(is_context):
        if ctx:
            if idx in drop:
                (promote if _borders_addition(raw_lines, raw_index[idx], dropped_raw)
                 else discard).add(ordinal)
            ordinal += 1
    added_lines = list(hunk.get('added_lines') or [])
    track_added = len(added_lines) == sum(1 for a in is_addition if a)
    out_lines: List[str] = []
    out_flags: List[bool] = []
    ordinal = 0
    n_added = 0
    for line, added in zip(new_lines, is_addition):
        if added:
            n_added += 1
        else:
            this, ordinal = ordinal, ordinal + 1
            if this in discard:
                continue
            if this in promote:
                added = True
                if track_added:
                    added_lines.insert(n_added, line)
                n_added += 1
        out_lines.append(line)
        out_flags.append(added)

    if hunk.get('old_count') == len(old_block):
        hunk['old_count'] = len(old_block) - len(drop)
    if hunk.get('new_count') == len(new_lines):
        hunk['new_count'] = len(out_lines)
    hunk['old_block'] = [line for idx, line in enumerate(old_block) if idx not in drop]
    hunk['new_lines'] = out_lines
    hunk['new_lines_is_addition'] = out_flags
    if track_added:
        hunk['added_lines'] = added_lines
    hunk['phantom_context_dropped'] = len(drop)
    return pos
