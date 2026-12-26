"""Which hunks the system ``patch`` applied with fuzz over a removal line.

``patch`` applies a hunk "with fuzz N" by ignoring the first and last N
lines of the hunk's old side when it looks for the place.  GNU patch limits
that to context lines.  The BSD patch macOS ships does not: a removal line
at the edge of a hunk is ignored for matching too, and whatever file line
sits at its position is then deleted.

Measured 2026-12-26 (tests/diff_test_cases/multi_chunk_changes): a hunk that
begins ``-# comment`` / `` def f():`` against a file with a blank line
between the two was reported ``Hunk #1 succeeded at 2 with fuzz 1 (offset 1
line)``.  The blank line was deleted, the comment the hunk removes was kept,
and the stage reported success.

A removal inside the fuzzed edge is accepted only when the file line patch
deleted for it is the line the hunk names.
"""
import re
from typing import Any, Dict, List, Tuple

_HUNK_HEADER = re.compile(r'^@@ -\d+(?:,\d+)? \+\d+(?:,\d+)? @@')


def old_sides(diff_text: str) -> List[List[Tuple[str, str]]]:
    """Per hunk, its old-side lines in order as ``(marker, text)``; marker
    is ``' '`` (context) or ``'-'`` (removal)."""
    hunks: List[List[Tuple[str, str]]] = []
    current = None
    for line in diff_text.splitlines():
        if _HUNK_HEADER.match(line):
            current = []
            hunks.append(current)
        elif line.startswith('diff --git '):
            current = None
        elif current is None or line.startswith('\\'):
            continue
        elif line.startswith('-'):
            current.append(('-', line[1:]))
        elif not line.startswith('+'):
            # A context line; an empty line is a blank context line whose
            # leading space was stripped.
            current.append((' ', line[1:]))
    return hunks


def unverified_fuzz_removals(diff_text: str, patch_status: Dict[int, Dict[str, Any]],
                             original_lines: List[str]) -> List[int]:
    """Numbers of the hunks ``patch`` reported as succeeded with fuzz whose
    fuzzed edge holds a removal line that is not the file line at the
    position patch applied it.

    ``patch_status`` is ``parse_patch_output``'s result (1-based hunk number
    to ``{status, position, fuzz}``); ``original_lines`` the file before the
    patch.  Whitespace at the ends of a line is not compared.
    """
    sides = old_sides(diff_text)
    unsafe: List[int] = []
    for number, info in sorted(patch_status.items()):
        fuzz = int(info.get('fuzz') or 0)
        if info.get('status') != 'succeeded' or fuzz <= 0 or not 1 <= number <= len(sides):
            continue
        old = sides[number - 1]
        position = info.get('position')
        edge = set(range(min(fuzz, len(old)))) | set(range(max(0, len(old) - fuzz), len(old)))
        for idx in sorted(edge):
            marker, text = old[idx]
            if marker != '-':
                continue
            at = (position - 1 + idx) if isinstance(position, int) else -1
            if not 0 <= at < len(original_lines) or original_lines[at].strip() != text.strip():
                unsafe.append(number)
                break
    return unsafe
