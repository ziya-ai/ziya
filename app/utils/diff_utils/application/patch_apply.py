from typing import List, Optional, Tuple, Dict, Any
import re
import logging
import difflib
from ..core.exceptions import PatchApplicationError
from ..core.config import get_max_offset, get_confidence_threshold
from ..core.utils import clamp
from ..parsing.diff_parser import parse_unified_diff_exact_plus
from .phantom_context import reconcile_phantom_blank_context
from ..validation.validators import normalize_line_for_comparison
from ..validation.duplicate_detector import verify_no_duplicates
from .fuzzy_match import find_best_chunk_position

# Configure logging
logger = logging.getLogger(__name__)

# Use the configuration system for confidence threshold
# This constant is kept for backward compatibility but should use get_confidence_threshold('medium')
MIN_CONFIDENCE = get_confidence_threshold('medium')  # Medium confidence threshold for fuzzy matching

from .hunk_alignment import apply_hunk_by_alignment, hunk_ops, indent_shift, shift_line, usable_shift

def _normalize_for_idempotency(line: str) -> str:
    """
    Normalize a line for idempotency-detection comparison.

    Wraps normalize_line_for_comparison() and additionally strips
    Ziya's backtick-escape convention (backslash-backtick -> backtick) so that a
    hunk's stored content (which has escaped backticks as shipped
    through the model/context pipeline) compares equal to the
    already-unescaped content written to the file on a prior apply.
    """
    normalized = normalize_line_for_comparison(line)
    # Undo escaped backticks. This is safe on already-unescaped input
    # (which contains no backslash-backtick sequences).
    return normalized.replace('\\' + '`', '`')

def _strip_trailing_line_comment(normalized_line: str) -> str:
    """
    Strip a trailing line-comment (// or #) from an already-normalized line.
    Only strips when the comment marker is preceded by whitespace (to avoid
    eating // inside URLs or # at start-of-line directives).
    Returns the line with trailing comment removed and re-stripped.
    """
    if not normalized_line:
        return normalized_line
    for marker in ('//', '#'):
        idx = 0
        while True:
            idx = normalized_line.find(marker, idx)
            if idx <= 0:
                break
            if normalized_line[idx - 1].isspace():
                return normalized_line[:idx].rstrip()
            idx += len(marker)
    return normalized_line

def _added_line_matches_file_line(normalized_added: str, normalized_file: str) -> bool:
    """
    Idempotency-comparison helper: true if the file line contains the added
    line's code content, allowing the file line to carry an extra trailing
    comment that the diff's added line does not carry. This handles the case
    where a previous (fuzzy / surgical) apply preserved a trailing comment
    from the removed context line while the hunk's +line had no comment.
    """
    if normalized_added == normalized_file:
        return True
    if not normalized_added:
        return False
    stripped_file = _strip_trailing_line_comment(normalized_file)
    return stripped_file == normalized_added

def _added_block_already_present(
    file_lines: List[str],
    added_lines: List[str],
    insert_pos: int,
    window: int = 50,
) -> bool:
    """
    Idempotency helper: check whether the given added_lines from a hunk
    are already present within a window of insert_pos. Handles both
    contiguous blocks (pure additions) and non-contiguous additions
    (diffs that interleave '+' and ' ' lines - the added lines are
    scattered among context lines in the final file).

    Used to guard the 'standard' fallback path from duplicating content
    when a hunk is being applied a second time (double-apply scenario).

    Comparison is whitespace-normalized and ignores line endings.
    Returns False for empty added_lines (nothing to verify).
    """
    if not added_lines:
        return False

    n = len(added_lines)
    file_count = len(file_lines)
    if n > file_count:
        return False

    normalized_added = [_normalize_for_idempotency(line) for line in added_lines]

    # First try: contiguous-block match (pure-addition case).
    cstart = max(0, insert_pos - window)
    cend = min(file_count - n, insert_pos + window)
    if cend >= cstart:
        for i in range(cstart, cend + 1):
            slice_norm = [
                _normalize_for_idempotency(line) for line in file_lines[i:i + n]
            ]
            if all(
                _added_line_matches_file_line(a, f)
                for a, f in zip(normalized_added, slice_norm)
            ):
                return True

    # Fallback: non-contiguous presence check. For diffs that interleave
    # '+' and ' ' lines (replace-and-add patterns), the added lines end
    # up scattered among context lines in the applied file. In that case
    # verify that every non-trivial added line appears somewhere within
    # an expanded window around insert_pos, in order.
    non_trivial = [(idx, norm) for idx, norm in enumerate(normalized_added) if norm]
    if not non_trivial:
        return False
    wstart = max(0, insert_pos - window)
    wend = min(file_count, insert_pos + window + n)
    window_norm = [_normalize_for_idempotency(line) for line in file_lines[wstart:wend]]
    search_from = 0
    for _idx, needle in non_trivial:
        found_at = -1
        for j in range(search_from, len(window_norm)):
            if _added_line_matches_file_line(needle, window_norm[j]):
                found_at = j
                break
        if found_at == -1:
            return False
        search_from = found_at + 1
    return True

def _removed_lines_missing_near(
    file_lines: List[str],
    removed_lines: List[str],
    position: int,
    before: int = 20,
    after: int = 60,
) -> List[str]:
    """
    The hunk's removed lines that occur nowhere in the file around
    ``position`` (whitespace-normalized; blank lines are not counted).

    The window is the one apply_surgical_changes_by_content searches.  Used
    where a hunk was placed by fuzzy match with mismatching context and
    neither surgical nor content-based application found anything to remove:
    a removed line that is absent means the hunk does not describe this part
    of the file, so writing its new block over the slice would destroy lines
    the diff never mentions.
    """
    start = max(0, position - before)
    end = min(len(file_lines), position + after)
    present = {normalize_line_for_comparison(line) for line in file_lines[start:end]}
    missing = []
    for line in removed_lines or []:
        norm = normalize_line_for_comparison(line)
        if norm and norm not in present:
            missing.append(line)
    return missing


def _expected_new_block_present(
    file_lines: List[str],
    hunk: Dict[str, Any],
    insert_pos: int,
    window: int = 200,
) -> bool:
    """
    Idempotency helper: check whether the hunk's expected post-apply content
    (derived from new_block / added+context lines) is already present in the
    file within a window of insert_pos. Used to guard against re-applying a
    hunk that was already applied on a previous pass.

    Comparison is whitespace-normalized.
    """
    new_block = hunk.get('new_block') or []
    # Strip diff prefix from new_block lines (' ' context, '+' added)
    expected = []
    for line in new_block:
        if not line:
            expected.append('')
        elif line.startswith('+') or line.startswith(' '):
            expected.append(line[1:])
        else:
            expected.append(line)
    # Fall back to added_lines if new_block is unusable
    if not expected:
        expected = list(hunk.get('added_lines') or [])
    if not expected:
        return False

    n = len(expected)
    file_count = len(file_lines)
    if n > file_count:
        return False

    normalized_expected = [normalize_line_for_comparison(l) for l in expected]
    start = max(0, insert_pos - window)
    end = min(file_count - n, insert_pos + window)
    if end < start:
        return False
    for i in range(start, end + 1):
        slice_norm = [normalize_line_for_comparison(file_lines[i + k]) for k in range(n)]
        if slice_norm == normalized_expected:
            return True
    return False

def _removed_lines_absent_from_window(
    file_lines: List[str],
    removed_lines: List[str],
    insert_pos: int,
    window: int = 50,
) -> bool:
    """
    Idempotency helper: return True when the hunk's removed_lines cannot be
    found as a contiguous block anywhere in a window around insert_pos.

    If the content that the hunk wants to remove is nowhere to be found near
    where the hunk expects to operate, the removal has almost certainly
    already happened on a prior apply, so re-applying would corrupt the file.

    Returns False if removed_lines is empty (no removal to verify).
    """
    if not removed_lines:
        return False

    n = len(removed_lines)
    file_count = len(file_lines)
    if n > file_count:
        # File is too short to contain the removed block -> absent.
        return True

    normalized_removed = [normalize_line_for_comparison(l) for l in removed_lines]
    # Ignore purely-empty normalized lines which give spurious matches.
    if not any(normalized_removed):
        return False

    start = max(0, insert_pos - window)
    end = min(file_count - n, insert_pos + window)
    if end < start:
        return True

    for i in range(start, end + 1):
        slice_norm = [
            normalize_line_for_comparison(line) for line in file_lines[i:i + n]
        ]
        if slice_norm == normalized_removed:
            return False
    return True

def _build_context_preserving_new_lines(
    hunk: Dict[str, Any],
    file_lines: List[str],
    insert_pos: int,
    new_lines_content: List[str],
    dominant_ending: str,
) -> List[str]:
    """
    Build the replacement block for a hunk, preserving context lines as they
    appear in the file rather than overwriting them with the diff's version.

    Used in the fuzzy-match fallback paths, where the diff's context lines may
    byte-differ from the file (e.g. the file contains a typo or a trailing
    comment that the diff's context line omits). Writing new_lines_content
    verbatim in that case would incorrectly "correct" the file's context lines.

    Strategy:
    - Lines whose stripped form appears in hunk['added_lines'] (and NOT in
      removed_lines) are treated as additions and taken from the diff.
    - Other lines are context (or the post-state of a replacement); take the
      corresponding line from the file at insert_pos + old_idx, where old_idx
      tracks advancement through the hunk's old_block.
    - For a replacement (added line whose old_block slot is a removed line),
      advance old_idx to consume the removed slot but still emit the diff's
      added text.

    Falls back to the diff's verbatim line if we'd run past the end of the file.
    """
    added_set = {a.strip() for a in hunk.get('added_lines', [])}
    removed_set = {r.strip() for r in hunk.get('removed_lines', [])}
    old_block = hunk.get('old_block', []) or []

    result: List[str] = []
    old_idx = 0
    for new_line in new_lines_content:
        new_stripped = new_line.strip()
        is_addition = new_stripped in added_set and new_stripped not in removed_set
        if is_addition:
            # If this addition replaces a removed line at the current old_idx,
            # advance old_idx to consume that slot.
            if old_idx < len(old_block) and old_block[old_idx].strip() in removed_set:
                old_idx += 1
            result.append(new_line if new_line.endswith('\n') else new_line + dominant_ending)
        else:
            # Context / unchanged line: preserve the file's version so we don't
            # overwrite typos, trailing comments, or other byte-level quirks
            # that the diff's context line doesn't reproduce.
            file_idx = insert_pos + old_idx
            if file_idx < len(file_lines):
                result.append(file_lines[file_idx])
            else:
                result.append(new_line if new_line.endswith('\n') else new_line + dominant_ending)
            old_idx += 1
    return result

def apply_surgical_changes(original_lines: List[str], hunk: Dict[str, Any], position: int) -> List[str]:
    """
    Apply only the actual changes from a hunk while preserving context lines.
    This prevents fuzzy matching from modifying context lines.
    """
    removed_lines = hunk.get('removed_lines', [])
    added_lines = hunk.get('added_lines', [])
    old_block = hunk.get('old_block', [])
    
    if not removed_lines or not added_lines or not old_block:
        return original_lines
    
    # Only apply surgical changes when removed/added counts match (1:1 replacement)
    if len(removed_lines) != len(added_lines):
        return original_lines
    
    # Find which positions in old_block are removed lines and map to removed_lines index
    removed_norm = [normalize_line_for_comparison(l) for l in removed_lines]
    old_block_norm = [normalize_line_for_comparison(l) for l in old_block]
    
    removed_map = {}  # old_block index -> removed_lines index
    removed_idx = 0
    for i, old_norm in enumerate(old_block_norm):
        if removed_idx < len(removed_norm) and old_norm == removed_norm[removed_idx]:
            removed_map[i] = removed_idx
            removed_idx += 1
    
    # Build new section: file's context + diff's changes
    result_lines = original_lines.copy()
    new_section = []
    added_idx = 0
    
    for i in range(len(old_block)):
        file_idx = position + i
        if file_idx >= len(original_lines):
            break
        
        if i in removed_map:
            # Replace with added line, preserving file's trailing comment/content
            if added_idx < len(added_lines):
                # Verify the file line actually matches what we expect to remove.
                # If context is offset (e.g. diff omitted a line), position+i
                # points at the wrong line and we'd corrupt the file.
                # Accept lines where the file has *trailing content* beyond the
                # removed text (e.g. a trailing comment that the diff omits).
                # The startswith relaxation preserves position-drift detection
                # (unrelated lines still fail) while allowing the trailing-
                # content preservation logic further down to run.
                file_norm = normalize_line_for_comparison(original_lines[file_idx])
                expected_norm = removed_norm[removed_map[i]]
                if file_norm != expected_norm and not file_norm.startswith(expected_norm):
                    return original_lines
                file_line = original_lines[file_idx]
                removed_line = removed_lines[removed_map[i]]
                added_line = added_lines[added_idx]
                
                # Check if file has trailing content after the removed part
                removed_stripped = removed_line.rstrip()
                file_stripped = file_line.rstrip()
                
                # If file has extra content after the removed line content, preserve it
                if file_stripped.startswith(removed_stripped) and len(file_stripped) > len(removed_stripped):
                    trailing = file_stripped[len(removed_stripped):]
                    new_line = added_line.rstrip('\r\n') + trailing
                else:
                    new_line = added_line.rstrip('\r\n')
                
                # Newline only (see the region rebuild above for why).
                line_ending = file_line[len(file_line.rstrip('\r\n')):]
                new_section.append(new_line + line_ending)
                added_idx += 1
        else:
            # Context - use file's version
            new_section.append(original_lines[file_idx])
    
    # Replace the section
    result_lines[position:position + len(new_section)] = new_section
    return result_lines


def _added_lines_straddle_context(hunk: Dict[str, Any]) -> bool:
    """True when the hunk's added lines are split by an intervening context line.

    Detected from new_lines_is_addition: an addition run, then a context line,
    then another addition run. In that shape the added lines are NOT a single
    contiguous block — each run belongs at a different file location relative to
    the context lines between them — so a flatten-at-one-point insertion would
    misplace the later run (e.g. a trailing 'return None' that belongs after an
    'except:' context line gets bunched into the 'try:' body instead).
    """
    flags = hunk.get('new_lines_is_addition') or []
    seen_add = False
    seen_ctx_after_add = False
    for is_add in flags:
        if is_add:
            if seen_ctx_after_add:
                return True  # addition AFTER a context line that followed an addition
            seen_add = True
        elif seen_add:
            seen_ctx_after_add = True
    return False


def _apply_changes_by_structure(original_lines: List[str], hunk: Dict[str, Any], position: int) -> Optional[List[str]]:
    """Content-anchored application that honors new_lines structure.

    Used when the diff's context lines byte-differ from the file (so positional
    application is unsafe) AND the added lines straddle a context boundary (so
    flattening them at a single point would misplace a run). Walks new_lines via
    new_lines_is_addition: every context line is located in the file by content
    (anchoring the rebuild to real file positions, never modifying context), and
    each added line is emitted in its structural position relative to those
    anchors. Returns the rebuilt file, or None if the structure can't be
    confidently mapped (caller then falls back to existing behavior).

    The rebuild drops a file line only when the hunk removes it or adds it
    back.  File lines between two anchors must be the hunk's removed lines
    there (replaced), its added lines there (already applied; kept), lines
    where the hunk changes nothing (kept), or its removed lines plus lines
    its additions repeat (a diff that left old lines out of its '-' side and
    wrote them again as '+'; replaced).  Anything else returns None.
    """
    new_lines = hunk.get('new_lines') or []
    flags = hunk.get('new_lines_is_addition') or []
    if not new_lines or len(flags) != len(new_lines):
        return None

    # Locate every context line in the file, in order, starting near position.
    # Context anchors must be found as a strictly increasing sequence so the
    # rebuilt region maps onto a real, contiguous span of the file.
    search_start = max(0, position - 20)
    search_end = min(len(original_lines), position + 80)
    ctx_norm_to_find = [
        normalize_line_for_comparison(l) for l, is_add in zip(new_lines, flags) if not is_add
    ]
    if not ctx_norm_to_find:
        return None  # no context anchors — not safe to rebuild this way

    ctx_file_idx: List[int] = []
    cursor = search_start
    for norm in ctx_norm_to_find:
        found = -1
        for i in range(cursor, search_end):
            if normalize_line_for_comparison(original_lines[i]) == norm:
                found = i
                break
        if found == -1:
            return None  # a context anchor is missing — bail to caller's fallback
        ctx_file_idx.append(found)
        cursor = found + 1

    region_start = ctx_file_idx[0]
    region_end = ctx_file_idx[-1] + 1  # inclusive of last context line

    # Removals that sit OUTSIDE the context-anchor span are not covered by the
    # region rebuild below: it replaces only [first anchor, last anchor], so a
    # hunk whose replacement is its tail (context ... then '-old' '+new' with
    # no trailing context) would re-emit the '+' lines and leave the '-' lines
    # in the file -- an additive insert instead of a replace (kimi-k3 half-apply,
    # 2026-09-23: duplicate dict keys, last-wins kept the OLD value). Derive the
    # leading/trailing removal runs from the raw old-side structure and widen
    # the region to consume them, but only when the file actually holds those
    # lines adjacent to the anchors. If it does not -- the file has drifted, or
    # this part of the hunk is already applied -- bail so the caller's
    # content-search and already-applied guards decide, rather than guess.
    raw = [l for l in (hunk.get('lines') or []) if not l.startswith('\\')]
    ctx_positions = [i for i, l in enumerate(raw) if not l.startswith(('+', '-'))]

    def _matches(file_slice: List[str], wanted: List[str]) -> bool:
        return len(file_slice) == len(wanted) and all(
            normalize_line_for_comparison(a) == normalize_line_for_comparison(b)
            for a, b in zip(file_slice, wanted)
        )

    def _without(seq: List[str], sub: List[str]) -> Optional[List[str]]:
        """``seq`` (normalized) minus ``sub`` taken out in order; None if
        ``sub`` is not an ordered subsequence of it."""
        rest: List[str] = []
        j = 0
        for x in seq:
            if j < len(sub) and x == sub[j]:
                j += 1
            else:
                rest.append(x)
        return rest if j == len(sub) else None

    def _norm(lines: List[str]) -> List[str]:
        return [normalize_line_for_comparison(l) for l in lines]

    # The hunk's removed lines, by where they sit among its context lines:
    # removed_runs[k] lies between context line k-1 and context line k.
    # None when the body does not have one context line per anchor.
    removed_runs: Optional[List[List[str]]] = [[]]
    for l in raw:
        if l.startswith('-'):
            removed_runs[-1].append(l[1:])
        elif not l.startswith('+'):
            removed_runs.append([])
    if len(removed_runs) != len(ctx_file_idx) + 1:
        removed_runs = None

    if raw and ctx_positions:
        lead_rm = [l[1:] for l in raw[:ctx_positions[0]] if l.startswith('-')]
        trail_rm = [l[1:] for l in raw[ctx_positions[-1] + 1:] if l.startswith('-')]

        # Blank file lines may sit between an edge removal run and its anchor
        # when the diff left them out of its old side (-comment directly
        # above the context "def f():", where the file has a blank line
        # between the two).  They are taken into the region only when the
        # hunk's additions at that edge hold as many blank lines, so the new
        # side still accounts for every line dropped (the rule the gaps
        # between anchors follow below).  Without this the rebuild bailed and
        # the caller flattened every added line of the hunk to the first
        # removal (multi_chunk_changes: the additions that belong below
        # line_1 landed above the def).
        first_ctx = next((i for i, a in enumerate(flags) if not a), len(flags))
        last_ctx = max((i for i, a in enumerate(flags) if not a), default=-1)
        lead_blank_adds = sum(1 for l in new_lines[:first_ctx] if not l.strip())
        trail_blank_adds = sum(1 for l in new_lines[last_ctx + 1:] if not l.strip())

        def _blank(lines: List[str]) -> bool:
            return all(not l.strip() for l in lines)

        if trail_rm:
            for skipped in range(trail_blank_adds + 1):
                lo = region_end + skipped
                if _blank(original_lines[region_end:lo]) and \
                        _matches(original_lines[lo:lo + len(trail_rm)], trail_rm):
                    region_end = lo + len(trail_rm)
                    break
            else:
                return None
        if lead_rm:
            for skipped in range(lead_blank_adds + 1):
                lo = region_start - skipped - len(lead_rm)
                if lo >= 0 and _blank(original_lines[lo + len(lead_rm):region_start]) and \
                        _matches(original_lines[lo:lo + len(lead_rm)], lead_rm):
                    region_start = lo
                    break
            else:
                return None

    # Only the newline is the line ending.  rstrip() also took the anchor's
    # trailing spaces into ``ending`` and stripped an added line's own
    # trailing whitespace, so a ``+`` line that legitimately ends in a space
    # came out without it (json_escape_sequence).
    ending = '\n'
    if region_start < len(original_lines):
        anchor = original_lines[region_start]
        ending = anchor[len(anchor.rstrip('\r\n')):] or '\n'

    # Rebuild the region: context lines preserved verbatim from the file (so we
    # never "fix" the file's own context), added lines taken from the diff.
    #
    # The anchors are found by content, first match from 20 lines above the
    # hunk, so one can land on a line that only looks like the context line:
    # a blank context line matched a blank line 18 lines up, and everything
    # between it and the next anchor (17 lines of unrelated code) was dropped
    # because the region was rebuilt from the hunk's lines alone.  Each gap
    # between anchors is now accounted for, and what the hunk does not remove
    # is kept.
    rebuilt: List[str] = []
    pending: List[str] = []   # added lines waiting for the next context line
    ctx_i = 0
    for line, is_add in zip(new_lines, flags):
        if is_add:
            pending.append(line.rstrip('\r\n') + ending)
            continue
        if ctx_i == 0:
            rebuilt.extend(pending)   # additions above the first context line
        else:
            gap = original_lines[ctx_file_idx[ctx_i - 1] + 1:ctx_file_idx[ctx_i]]
            removed = removed_runs[ctx_i] if removed_runs is not None else None
            if removed is not None and _matches(gap, removed):
                rebuilt.extend(pending)   # the removed lines, replaced (or a plain insertion)
            elif _matches(gap, pending):
                rebuilt.extend(gap)       # this part of the hunk is already in the file
            elif removed == [] and not pending:
                rebuilt.extend(gap)       # the hunk changes nothing here: not its lines to drop
            elif removed is None and not gap:
                rebuilt.extend(pending)
            else:
                # The diff may have left file lines out of its old side and
                # written them again as additions (mui_chat_history_tree_
                # optimization).  Then every line here is either removed by
                # the hunk or added back by it, and the additions stand for
                # the whole gap.
                extra = _without(_norm(gap), _norm(removed)) if removed is not None else None
                if extra is not None and _without(_norm(pending), extra) is not None:
                    rebuilt.extend(pending)
                else:
                    return None           # lines the hunk does not account for
        pending = []
        rebuilt.append(original_lines[ctx_file_idx[ctx_i]])
        ctx_i += 1
    rebuilt.extend(pending)           # additions below the last context line

    result = original_lines[:region_start] + rebuilt + original_lines[region_end:]
    return result


def apply_surgical_changes_by_content(original_lines: List[str], hunk: Dict[str, Any], position: int) -> List[str]:
    """
    Apply changes by finding removed lines by content, not position.
    Used when context doesn't match (diff has wrong context lines).
    Context lines are NEVER modified - only removed_lines are touched.
    """
    removed_lines = hunk.get('removed_lines', [])
    added_lines = hunk.get('added_lines', [])
    
    if not removed_lines or not added_lines:
        return original_lines

    # When the added lines straddle a context boundary (an addition run, a
    # context line, then another addition run — e.g. a trailing 'return None'
    # that belongs after an 'except:' context line), the flatten-at-one-point
    # logic below would dump every added line at the first removal position,
    # bunching the later run into the wrong block. Use a structure-aware rebuild
    # that anchors on the file's real context-line positions instead.
    if _added_lines_straddle_context(hunk):
        structured = _apply_changes_by_structure(original_lines, hunk, position)
        if structured is not None and structured != original_lines:
            return structured
        if structured is None:
            # The structure cannot be mapped (a context line of the diff is
            # not in the file, e.g. a changed line written as context).  The
            # flatten step below is still wrong for this shape: it put eight
            # additions that belong at seven places after the first removed
            # line and reported success (MRE_special_regex_characters).
            # Change nothing; the caller applies the hunk by position, which
            # keeps each addition where the hunk has it.
            return original_lines
    
    # The hunk's own structure decides which file lines go and where the
    # added lines land.  The search below takes the first line equal to each
    # removed line from 20 lines above the hunk and puts every added line at
    # the first of them: a removed '"""' matched the docstring closer of the
    # function above, and two added comment lines landed inside that
    # docstring (MRE_comment_only_changes, hunk 6).
    ending = '\n'
    if 0 <= position < len(original_lines):
        ending = original_lines[position][len(original_lines[position].rstrip('\r\n')):] or '\n'
    aligned = apply_hunk_by_alignment(original_lines, hunk, position,
                                      normalize_line_for_comparison, ending)
    if aligned is not None:
        return aligned

    # What is left is a hunk whose old side cannot be mapped onto the file.
    # Only one shape is still applied: a single block of removed lines with
    # the added lines directly after it, where that block is in the file as
    # one piece.  Removed lines used to be looked up one at a time, first
    # hit from 20 lines above, and every added line put at the first of
    # them; with several change blocks, or a removed line that also occurs
    # above the hunk, that deleted lines the hunk does not name.
    ops = hunk_ops(hunk)
    if ops is None:
        return original_lines
    markers = ''.join(m for m, _t in ops).strip(' ')
    if not re.fullmatch(r'-+\++', markers):
        return original_lines
    removed_norm = [normalize_line_for_comparison(l) for l in removed_lines]
    n = len(removed_norm)
    search_start = max(0, position - 20)
    search_end = min(len(original_lines), position + 60)
    candidates = [
        i for i in range(search_start, search_end - n + 1)
        if [normalize_line_for_comparison(l) for l in original_lines[i:i + n]] == removed_norm
    ]
    if not candidates:
        return original_lines
    first_removed = next(i for i, (m, _t) in enumerate(x for x in ops if x[0] != '+') if m == '-')
    expected = position + first_removed
    best = min(abs(c - expected) for c in candidates)
    nearest = [c for c in candidates if abs(c - expected) == best]
    if len(nearest) != 1:
        return original_lines   # two places equally near: not ours to choose
    first_pos = nearest[0]
    ending = original_lines[first_pos][len(original_lines[first_pos].rstrip('\r\n')):] or '\n'
    return (original_lines[:first_pos]
            + [line.rstrip('\r\n') + ending for line in added_lines]
            + original_lines[first_pos + n:])


def _added_signature_present(file_lines: List[str], added_lines: List[str]) -> bool:
    """True when a long addition (more than 10 lines) is already in the file,
    judged by its first five lines."""
    if not added_lines or len(added_lines) <= 10:
        return False
    signature = '\n'.join(line.strip() for line in added_lines[:5] if line.strip())
    if not signature:
        return False
    return signature in '\n'.join(line.strip() for line in file_lines if line.strip())


def is_whitespace_only_change(old_lines: List[str], new_lines: List[str]) -> bool:
    """
    Check if the difference between old_lines and new_lines is only whitespace.
    
    Args:
        old_lines: The original lines
        new_lines: The new lines
        
    Returns:
        True if the only differences are whitespace, False otherwise
    """
    if len(old_lines) != len(new_lines):
        return False
    
    for old_line, new_line in zip(old_lines, new_lines):
        # Compare the lines ignoring whitespace
        if old_line.strip() != new_line.strip():
            return False
    
    return True

def verify_line_delta(hunk_idx: int, hunk: Dict[str, Any], insert_pos: int, end_remove_pos: int, 
                      new_lines_count: int) -> None:
    """Verify the line delta matches expected change."""
    expected_delta = len(hunk.get('added_lines', [])) - len(hunk.get('removed_lines', []))
    actual_removed = end_remove_pos - insert_pos
    actual_delta = new_lines_count - actual_removed
    
    
    if actual_delta != expected_delta:
        logger.warning(
            f"Hunk #{hunk_idx}: Line delta mismatch! "
            f"Expected {expected_delta} (added={len(hunk.get('added_lines', []))}, "
            f"removed={len(hunk.get('removed_lines', []))}), "
            f"got {actual_delta} (inserted={new_lines_count}, removed={actual_removed})"
        )

def _build_low_confidence_diagnostic(
    hunk_idx: int,
    h: Dict[str, Any],
    final_lines_with_endings: List[str],
    fuzzy_initial_pos_search: int,
    fuzzy_best_ratio: float,
) -> Dict[str, Any]:
    """
    Build a rich diagnostic for a low-confidence fuzzy match failure.

    The bare (ratio, hunk_idx) signal emitted previously led callers — especially
    LLM-driven retry loops — to misdiagnose content mismatches as line-number
    problems and retry with only the @@ header changed. This helper recomputes
    the best candidate region in the current file, diffs it against the hunk's
    expected old_block, and classifies the likely cause so the caller can make
    a corrective edit instead of spinning.
    """
    expected = list(h.get('old_block') or [])
    expected_len = len(expected)

    # Rescan locally for the best candidate window using the same fast
    # similarity metric the fuzzy matcher uses. This is O(search_radius) and
    # only runs on failure, so cost is negligible.
    try:
        from .fuzzy_match import calculate_fast_similarity
        from ..core.config import get_search_radius
        radius = get_search_radius()
    except Exception:
        calculate_fast_similarity = None
        radius = 200

    best_pos = fuzzy_initial_pos_search
    best_ratio = 0.0
    if expected_len > 0 and calculate_fast_similarity is not None:
        lo = max(0, fuzzy_initial_pos_search - radius)
        hi = min(len(final_lines_with_endings) - expected_len, fuzzy_initial_pos_search + radius)
        if hi >= lo:
            for pos in range(lo, hi + 1):
                slice_ = final_lines_with_endings[pos:pos + expected_len]
                r = calculate_fast_similarity(expected, slice_)
                if r > best_ratio:
                    best_ratio = r
                    best_pos = pos

    candidate = final_lines_with_endings[best_pos:best_pos + expected_len] if expected_len else []

    # Line-by-line classification (on stripped line endings; preserve indentation).
    def _strip_eol(s: str) -> str:
        return s.rstrip('\r\n')

    per_line = []
    blank_mismatch = False
    indent_mismatch = False
    content_mismatch = False
    ws_trailing_mismatch = False
    matching = 0
    for i in range(expected_len):
        exp = _strip_eol(expected[i]) if i < len(expected) else ''
        act = _strip_eol(candidate[i]) if i < len(candidate) else ''
        if exp == act:
            matching += 1
            status = 'match'
        elif exp.strip() == '' and act.strip() == '':
            # Both blank but differ — trailing whitespace only
            ws_trailing_mismatch = True
            status = 'blank_whitespace_differs'
        elif (exp.strip() == '') != (act.strip() == ''):
            blank_mismatch = True
            status = 'blank_line_mismatch'
        elif exp.strip() == act.strip():
            indent_mismatch = True
            status = 'indent_differs'
        elif exp.rstrip() == act.rstrip():
            ws_trailing_mismatch = True
            status = 'trailing_ws_differs'
        else:
            content_mismatch = True
            status = 'content_differs'
        per_line.append({
            'offset': i,
            'file_line': best_pos + i + 1,  # 1-based file line
            'status': status,
            'expected': exp,
            'actual': act,
        })

    # Cause classification, ordered by actionability.
    if content_mismatch:
        likely_cause = 'context_does_not_exist_in_file'
        hint = ('The hunk\'s context lines do not match the file at or near the '
                'expected region. Re-read the current file content and regenerate '
                'the hunk from scratch. Do NOT adjust only the @@ header line '
                'numbers — the engine locates hunks by content similarity, not by '
                'the @@ numbers.')
    elif indent_mismatch:
        likely_cause = 'indentation_mismatch'
        hint = ('Context lines match by stripped content but indentation differs. '
                'Fix the leading whitespace on context lines to match the file exactly.')
    elif blank_mismatch or ws_trailing_mismatch:
        likely_cause = 'whitespace_or_blank_line_mismatch'
        hint = ('Context matches except for blank-line or trailing-whitespace '
                'differences. Ensure each blank context line in the diff is a '
                'single space followed by newline, and match trailing whitespace.')
    else:
        likely_cause = 'ambiguous_or_duplicate_anchor'
        hint = ('The hunk\'s leading context appears to match multiple regions '
                'weakly. Add more unique context lines (function/class/selector '
                'headers) so the anchor is unambiguous.')

    return {
        'best_candidate_position': best_pos,
        'best_candidate_ratio': round(best_ratio, 3),
        'expected_lines': expected_len,
        'matching_lines': matching,
        'per_line': per_line[:expected_len],  # bounded by hunk size
        'likely_cause': likely_cause,
        'hint': hint,
    }

def apply_diff_with_difflib_hybrid_forced_hunks(
    file_path: str, hunks: List[Dict[str, Any]], original_lines_with_endings: List[str],
    skip_hunks: List[int] = None
) -> List[str]:
    """
    Apply a diff using difflib with pre-parsed hunks (including merged hunks).
    This version accepts parsed hunks directly instead of parsing diff content.

    Args:
        file_path: Path to the file to modify
        hunks: List of parsed hunks (potentially including merged hunks)
        original_lines_with_endings: The original file content as a list of lines,
          preserving original line endings.
        skip_hunks: Optional list of hunk IDs to skip (already applied)

    Returns:
        The modified file content as a list of lines, preserving original line endings.
    """    

    logger.info(f"Applying diff to {file_path} using hybrid difflib with pre-parsed hunks")
    
    # Initialize skip_hunks if not provided
    if skip_hunks is None:
        skip_hunks = []
    
    if skip_hunks:
        logger.info(f"Skipping already applied hunks: {skip_hunks}")

    # --- Line Ending and Final Newline Detection ---
    has_final_newline = original_lines_with_endings[-1].endswith('\n') if original_lines_with_endings else True
    
    # Use the provided hunks directly (no parsing needed)
    if not hunks:
         logger.warning("No hunks provided to apply.")
         return original_lines_with_endings
    logger.debug(f"Using {len(hunks)} pre-parsed hunks for difflib")
    
    hunk_failures = []
    final_lines_with_endings = original_lines_with_endings.copy()
    offset = 0

    # Sort hunks by old_start
    # This ensures we process hunks in order of their appearance in the original file
    hunks.sort(key=lambda h: h['old_start'])

    for hunk_idx, hunk in enumerate(hunks, 1):
        hunk_number = hunk.get('number', hunk_idx)
        
        # Skip hunks that are in the skip list
        if hunk_number in skip_hunks:
            logger.info(f"Skipping hunk #{hunk_number} as requested")
            continue
        
        # Check if this hunk's added content already exists in the file (duplicate from previous hunk)
        added_lines = hunk.get('added_lines', [])
        logger.debug(f"Hunk #{hunk_number}: has {len(added_lines)} added_lines")
        if added_lines and len(added_lines) > 10:  # Only check substantial additions
            # Use first and last few lines as signature to detect duplicates
            signature_lines = added_lines[:5] + added_lines[-5:]
            signature = '\n'.join([line.strip() for line in signature_lines if line.strip()])
            
            # Check if this signature exists in the current file state
            file_content = '\n'.join([line.strip() for line in final_lines_with_endings if line.strip()])
            if signature and signature in file_content:
                logger.warning(f"Hunk #{hunk_number}: Added content signature already exists in file, skipping to avoid duplication")
                continue
        
        # PRIORITY: If this hunk has a corrected line number with high confidence, use it directly
        if hunk.get('line_number_corrected') and hunk.get('correction_confidence', 0) > 0.80:
            logger.info(f"Hunk #{hunk_number}: Using corrected line number {hunk['old_start']} (confidence {hunk.get('correction_confidence'):.2f})")
            old_start_0based = hunk['old_start'] - 1
            old_block = hunk.get('old_block', [])
            new_lines = hunk.get('new_lines', [])
            
            if old_start_0based >= 0 and old_start_0based + len(old_block) <= len(final_lines_with_endings):
                # Verify the context matches at this position
                file_slice = final_lines_with_endings[old_start_0based:old_start_0based + len(old_block)]
                normalized_file = [normalize_line_for_comparison(line) for line in file_slice]
                normalized_old = [normalize_line_for_comparison(line) for line in old_block]
                
                if normalized_file == normalized_old:
                    # Perfect match - apply directly
                    # Detect dominant line ending
                    original_content_str = "".join(original_lines_with_endings)
                    crlf_count = original_content_str.count('\r\n')
                    lf_count = original_content_str.count('\n') - crlf_count
                    dominant_ending = '\r\n' if crlf_count > lf_count else '\n'
                    
                    new_lines_with_endings = [line + dominant_ending if not line.endswith('\n') else line for line in new_lines]
                    final_lines_with_endings[old_start_0based:old_start_0based + len(old_block)] = new_lines_with_endings
                    logger.info(f"Hunk #{hunk_number}: Applied at corrected position {old_start_0based}")
                    
                    # Update offset for subsequent hunks
                    offset += len(new_lines) - len(old_block)
                    continue
                else:
                    logger.warning(f"Hunk #{hunk_number}: Context mismatch at corrected position, falling back to normal processing")
            
        logger.debug(f"Processing hunk #{hunk_number}: old_start={hunk['old_start']}, old_count={hunk['old_count']}")
        
        # Get hunk data
        old_start = hunk['old_start']
        old_count = hunk['old_count']  # From hunk header - may include context not in old_block
        new_lines = hunk.get('new_lines', [])
        old_block = hunk.get('old_block', [])
        
        # CRITICAL: Use actual old_block length, not old_count from header
        # old_count includes all lines in the range, but old_block only has the lines in the diff
        actual_old_count = len(old_block)
        
        # Calculate the position in the current file (accounting for offset)
        target_start = old_start - 1 + offset  # Convert to 0-based indexing
        
        logger.debug(f"Hunk #{hunk_number}: original position {old_start}, offset {offset}, target position {target_start}")
        
        # Verify that the old content matches what we expect
        if target_start + actual_old_count <= len(final_lines_with_endings):
            current_slice = final_lines_with_endings[target_start:target_start + actual_old_count]
            
            logger.debug(f"Hunk #{hunk_number}: comparing {len(current_slice)} current lines with {len(old_block)} expected lines")
            if len(current_slice) > 0 and len(old_block) > 0:
                logger.debug(f"Hunk #{hunk_number}: first current line: {repr(current_slice[0].rstrip())}")
                logger.debug(f"Hunk #{hunk_number}: first expected line: {repr(old_block[0].rstrip())}")
            
            # Check if the old_block matches the current file content
            if len(current_slice) == len(old_block):
                match = True
                for i, (current_line, expected_line) in enumerate(zip(current_slice, old_block)):
                    # Remove line endings for comparison
                    current_clean = current_line.rstrip('\n\r')
                    expected_clean = expected_line.rstrip('\n\r')
                    if current_clean != expected_clean:
                        match = False
                        logger.debug(f"Hunk #{hunk_number} line {i} mismatch: got {repr(current_clean)}, expected {repr(expected_clean)}")
                        break
                
                if match:
                    logger.info(f"Hunk #{hunk_number}: Exact match found, applying changes")
                    
                    # Check if we have positional information for pure additions
                    new_lines_is_addition = hunk.get('new_lines_is_addition', [])
                    is_pure_addition = len(hunk.get('removed_lines', [])) == 0 and len(hunk.get('added_lines', [])) > 0
                    
                    if is_pure_addition and new_lines_is_addition:
                        logger.info(f"Hunk #{hunk_number}: Pure addition with positional info - {len(new_lines_is_addition)} markers")
                    
                    # Apply the hunk by replacing the old content with new content
                    # Preserve original line endings
                    new_lines_with_endings = []
                    for line in new_lines:
                        if line.endswith('\n'):
                            new_lines_with_endings.append(line)
                        else:
                            # Add line ending if the original file had them
                            if has_final_newline or len(new_lines_with_endings) < len(new_lines) - 1:
                                new_lines_with_endings.append(line + '\n')
                            else:
                                new_lines_with_endings.append(line)
                    
                    # Replace the old content with new content
                    final_lines_with_endings[target_start:target_start + actual_old_count] = new_lines_with_endings
                    
                    # Update offset for subsequent hunks
                    offset += len(new_lines_with_endings) - actual_old_count
                    
                    logger.info(f"Hunk #{hunk_number}: Successfully applied")
                    continue
                else:
                    logger.warning(f"Hunk #{hunk_number}: Content mismatch at calculated position {target_start}")
            else:
                logger.warning(f"Hunk #{hunk_number}: Size mismatch at calculated position {target_start} - expected {len(old_block)} lines, got {len(current_slice)}")
        else:
            logger.warning(f"Hunk #{hunk_number}: Target position {target_start}+{old_count} exceeds file length {len(final_lines_with_endings)}")
        
        # If exact position doesn't work, try to find the content nearby
        logger.info(f"Hunk #{hunk_number}: Searching for content in nearby positions")
        found_position = None
        
        # Search in a reasonable range around the target position
        search_start = max(0, target_start - 5)
        search_end = min(len(final_lines_with_endings), target_start + 10)
        
        for search_pos in range(search_start, search_end):
            if search_pos + actual_old_count <= len(final_lines_with_endings):
                search_slice = final_lines_with_endings[search_pos:search_pos + actual_old_count]
                
                if len(search_slice) == len(old_block):
                    search_match = True
                    for i, (current_line, expected_line) in enumerate(zip(search_slice, old_block)):
                        current_clean = current_line.rstrip('\n\r')
                        expected_clean = expected_line.rstrip('\n\r')
                        if current_clean != expected_clean:
                            search_match = False
                            break
                    
                    if search_match:
                        found_position = search_pos
                        logger.info(f"Hunk #{hunk_number}: Found matching content at position {found_position}")
                        break
        
        if found_position is not None:
            # Apply the hunk at the found position
            new_lines_with_endings = []
            for line in new_lines:
                if line.endswith('\n'):
                    new_lines_with_endings.append(line)
                else:
                    if has_final_newline or len(new_lines_with_endings) < len(new_lines) - 1:
                        new_lines_with_endings.append(line + '\n')
                    else:
                        new_lines_with_endings.append(line)
            
            # Replace the old content with new content
            final_lines_with_endings[found_position:found_position + actual_old_count] = new_lines_with_endings
            
            # Update offset for subsequent hunks (adjust based on actual position used)
            position_adjustment = found_position - target_start
            offset += len(new_lines_with_endings) - actual_old_count + position_adjustment
            
            logger.info(f"Hunk #{hunk_number}: Successfully applied at position {found_position}")
            continue
        
        # If we get here, the hunk couldn't be applied exactly
        hunk_failures.append({
            "hunk": hunk_number,
            "error": "Could not apply hunk exactly",
            "details": f"Position {target_start}, old_count {old_count}"
        })
        logger.error(f"Hunk #{hunk_number}: Failed to apply")

    if hunk_failures:
        logger.error(f"Failed to apply {len(hunk_failures)} hunks: {[f['hunk'] for f in hunk_failures]}")
        # For now, return the partial result
        # In a more robust implementation, we might want to raise an exception
    
    logger.info(f"Applied {len(hunks) - len(hunk_failures)}/{len(hunks)} hunks successfully")
    return final_lines_with_endings


def apply_diff_with_difflib_hybrid_forced(
    file_path: str, diff_content: str, original_lines_with_endings: List[str],
    skip_hunks: List[int] = None
) -> List[str]:
    """
    Apply a diff using difflib with special case handling and precise line ending/whitespace preservation.
    (Refactored to inline nested function logic - Corrected)

    Args:
        file_path: Path to the file to modify
        diff_content: The diff content to apply 
        original_lines_with_endings: The original file content as a list of lines,
          preserving original line endings.
        skip_hunks: Optional list of hunk IDs to skip (already applied)

    Returns:
        The modified file content as a list of lines, preserving original line endings.
    """    

    logger.info(f"Applying diff to {file_path} using hybrid difflib (forced - inlined)")
    
    # Initialize skip_hunks if not provided
    if skip_hunks is None:
        skip_hunks = []
    
    if skip_hunks:
        logger.info(f"Skipping already applied hunks: {skip_hunks}")

    # --- Line Ending and Final Newline Detection ---
    has_final_newline = original_lines_with_endings[-1].endswith('\n') if original_lines_with_endings else True
    
    # --- Parse Hunks ---
    hunks = list(parse_unified_diff_exact_plus(diff_content, file_path))
    
    # --- Detect Whitespace-Only Changes ---
    from ..application.whitespace_handler import is_whitespace_only_diff
    whitespace_only_hunks = []
    for i, h in enumerate(hunks):
        if is_whitespace_only_diff(h):
            whitespace_only_hunks.append(i+1)  # 1-based indexing for hunk IDs
    
    if whitespace_only_hunks:
        logger.info(f"Detected whitespace-only changes in hunks: {whitespace_only_hunks}")
        # For whitespace-only changes, we'll force application even if they're marked as already applied
        skip_hunks = [h for h in skip_hunks if h not in whitespace_only_hunks]
    original_content_str = "".join(original_lines_with_endings)
    crlf_count = original_content_str.count('\r\n')
    lf_count = original_content_str.count('\n') - crlf_count
    # For empty files or when counts are equal, default to Unix line endings (\n)
    if crlf_count == 0 and lf_count == 0:
        dominant_ending = '\n'  # Default to Unix line endings for empty files
    else:
        dominant_ending = '\r\n' if crlf_count > lf_count else '\n'
    original_had_final_newline = original_content_str.endswith(('\n', '\r\n'))
    
    logger.debug(f"Detected dominant line ending: {repr(dominant_ending)}")
    logger.debug(f"Original file had final newline: {original_had_final_newline}")

    # Parse hunks
    hunks = list(parse_unified_diff_exact_plus(diff_content, file_path))
    if not hunks:
         logger.warning("No hunks parsed from diff content.")
         return original_lines_with_endings
    logger.debug(f"Parsed {len(hunks)} hunks for difflib")
    
    hunk_failures = []
    final_lines_with_endings = original_lines_with_endings.copy()
    offset = 0

    # Sort hunks by old_start
    # This ensures we process hunks in order of their appearance in the original file
    hunks.sort(key=lambda h: h['old_start'])
    
    # Track applied hunks for better line number adjustment
    applied_hunks = []

    for hunk_idx, h in enumerate(hunks, start=1):
        # Skip hunks the caller listed (already in the file, or refused).
        # Checked before every way of applying a hunk: it used to sit below
        # the corrected-position and short-content paths, which applied a
        # listed hunk wherever its old lines still matched.
        if h.get('number') in skip_hunks:
            logger.info(f"Skipping hunk #{hunk_idx} (ID #{h.get('number')}) as it's in the skip list")
            continue

        # PRIORITY: If this hunk has a corrected line number with high confidence, use it directly
        if h.get('line_number_corrected') and h.get('correction_confidence', 0) > 0.80:
            logger.info(f"Hunk #{hunk_idx}: Using corrected line number {h['old_start']} (confidence {h.get('correction_confidence'):.2f})")
            # Apply the hunk directly at the corrected position
            old_start_0based = h['old_start'] - 1
            old_block = h.get('old_block', [])
            new_lines = h.get('new_lines', [])
            
            # Determine how many lines to replace: use header's old_count when
            # the diff is truncated (old_block shorter than old_count).
            old_count_header = h.get('old_count', len(old_block))
            replace_count = max(old_count_header, len(old_block))
            available = len(final_lines_with_endings) - old_start_0based
            replace_count = min(replace_count, available)
            
            # How many old_block lines we can actually verify against the file
            verify_count = min(len(old_block), available)
            
            if old_start_0based >= 0 and verify_count > 0:
                # Verify the context matches at this position (partial OK at EOF)
                file_slice = final_lines_with_endings[old_start_0based:old_start_0based + verify_count]
                normalized_file = [normalize_line_for_comparison(line) for line in file_slice]
                normalized_old = [normalize_line_for_comparison(line) for line in old_block[:verify_count]]
                
                if normalized_file == normalized_old:
                    # Match confirmed — apply directly
                    new_lines_with_endings = [line + dominant_ending if not line.endswith('\n') else line for line in new_lines]
                    final_lines_with_endings[old_start_0based:old_start_0based + replace_count] = new_lines_with_endings
                    logger.info(f"Hunk #{hunk_idx}: Applied at corrected position {old_start_0based}")
                    
                    # Track this hunk as applied
                    applied_hunks.append((h, old_start_0based, replace_count, len(new_lines)))
                    offset += len(new_lines) - replace_count
                    continue
                else:
                    logger.warning(f"Hunk #{hunk_idx}: Context mismatch at corrected position, falling back to normal processing")
        
        # Use exact matching when added content is mostly whitespace/short tokens
        exact_match_applied = False
        old_block = h.get('old_block', [])
        added_lines = h.get('added_lines', [])
        
        # Check if added lines are short/whitespace-heavy (problematic for fuzzy matching)
        if old_block and added_lines:
            avg_added_length = sum(len(line.strip()) for line in added_lines) / len(added_lines)
            if avg_added_length <= 5:  # Very short content that fuzzy matching struggles with
                for pos in range(len(final_lines_with_endings) - len(old_block) + 1):
                    file_slice = final_lines_with_endings[pos:pos + len(old_block)]
                    if [normalize_line_for_comparison(line) for line in file_slice] == [normalize_line_for_comparison(line) for line in old_block]:
                        # Found exact match - apply immediately
                        new_lines_with_endings = [line + dominant_ending if not line.endswith('\n') else line for line in h['new_lines']]
                        final_lines_with_endings[pos:pos + len(old_block)] = new_lines_with_endings
                        logger.info(f"Hunk #{hunk_idx}: Applied using exact match for short content at position {pos}")
                        exact_match_applied = True
                        break
        
        if exact_match_applied:
            continue  # Skip to next hunk
        
        # Initialize fuzzy match tracking
        fuzzy_match_applied = False
        skip_duplicate_check = False  # Initialize duplicate check flag

        logger.debug(f"Processing hunk #{hunk_idx} with offset {offset}")
        logger.debug(f"Hunk #{hunk_idx}: Raw old_start={h['old_start']}")

        # --- Inlined calculate_initial_positions ---
        old_start_0based = h['old_start'] - 1
        old_count_header = h['old_count']
        
        # For multi-hunk diffs, we need to adjust the position based on previously applied hunks
        # This is especially important when hunks are close together or overlapping
        if applied_hunks:
            # Calculate a more accurate position based on previously applied hunks
            # This mimics how the system patch command calculates positions
            adjusted_pos = old_start_0based
            
            # Apply offsets from all previously applied hunks
            for prev_h, prev_pos, prev_removed, prev_added in applied_hunks:
                # If the current hunk is after the previous hunk in the original file
                if h['old_start'] > prev_h['old_start']:
                    # Calculate how the previous hunk affects this hunk's position
                    if old_start_0based >= prev_h['old_start'] + prev_h['old_count'] - 1:
                        # Current hunk is completely after the previous hunk
                        # Adjust by the net change in lines
                        adjusted_pos += (prev_added - prev_removed)
            
            # Use the adjusted position instead of the simple offset
            initial_pos = clamp(adjusted_pos, 0, len(final_lines_with_endings))
            logger.debug(f"Hunk #{hunk_idx}: Multi-hunk adjusted position={initial_pos} (original={old_start_0based})")
        else:
            # For the first hunk or when there are no applied hunks yet, use the simple offset
            initial_pos = clamp(old_start_0based + offset, 0, len(final_lines_with_endings))
            logger.debug(f"Hunk #{hunk_idx}: Adjusted initial_pos={initial_pos} (original={old_start_0based}, offset={offset})")
        
        # For pure additions, if the hunk header line number doesn't match the context,
        # search for where the context lines actually are in the file
        is_pure_addition = len(h.get('removed_lines', [])) == 0 and len(h.get('added_lines', [])) > 0
        if is_pure_addition and h.get('old_block'):
            # Check if context matches at initial_pos
            context_matches_at_initial = False
            if initial_pos + len(h['old_block']) <= len(final_lines_with_endings):
                file_slice = final_lines_with_endings[initial_pos : initial_pos + len(h['old_block'])]
                normalized_file = [normalize_line_for_comparison(line) for line in file_slice]
                normalized_context = [normalize_line_for_comparison(line) for line in h['old_block']]
                context_matches_at_initial = (normalized_file == normalized_context)
            
            if not context_matches_at_initial:
                # Search for the context lines in the file
                logger.debug(f"Hunk #{hunk_idx}: Pure addition context doesn't match at initial_pos={initial_pos}, searching for context...")
                normalized_context = [normalize_line_for_comparison(line) for line in h['old_block']]
                
                candidate_positions = [
                    search_pos
                    for search_pos in range(len(final_lines_with_endings) - len(h['old_block']) + 1)
                    if [normalize_line_for_comparison(line)
                        for line in final_lines_with_endings[search_pos : search_pos + len(h['old_block'])]]
                       == normalized_context
                ]
                if len(candidate_positions) == 1:
                    # The context is a distinctive anchor: it occurs exactly once
                    # in the file, just not at the header line (the diff drifted).
                    # Placing here is unambiguous.
                    initial_pos = candidate_positions[0]
                    logger.info(f"Hunk #{hunk_idx}: Pure addition context uniquely relocated to {initial_pos} (header said other)")
                elif len(candidate_positions) > 1:
                    # The context is NOT distinctive: it matches several positions
                    # and none of them is the header line. There is no
                    # language-agnostic way to know which one the author meant
                    # (e.g. a lone '"""'/'}' that recurs throughout the file), so
                    # guessing risks silently inserting at the wrong place. Refuse
                    # to place this hunk and fail loudly instead of corrupting the
                    # file. Distinctive diffs (unique context, or context matching
                    # at the header) are unaffected.
                    logger.error(
                        f"Hunk #{hunk_idx}: Pure addition has a non-distinctive context line "
                        f"matching {len(candidate_positions)} positions {candidate_positions} "
                        f"and none at header {initial_pos}; refusing to guess placement."
                    )
                    hunk_failures.append((
                        f"Ambiguous pure-addition placement for Hunk #{hunk_idx}",
                        {
                            "status": "error",
                            "type": "ambiguous_pure_addition_context",
                            "hunk": hunk_idx,
                            "candidates": candidate_positions,
                            "header_position": initial_pos,
                        },
                    ))
                    continue
        
        available_lines = len(final_lines_with_endings) - initial_pos
        actual_old_block_count = len(h['old_block'])
        end_remove_calc = min(initial_pos + actual_old_block_count, len(final_lines_with_endings))
        logger.debug(f"Hunk #{hunk_idx}: Calculated positions - initial_pos={initial_pos}, actual_old_block_count={actual_old_block_count}, end_remove_calc={end_remove_calc}")
        # --- End Inlined ---

        remove_pos = -1 # Initialize remove_pos for this iteration

        # --- Inlined try_strict_match ---
        strict_ok = False
        strict_checked_pos = initial_pos # Position to check for strict match
        old_block_lines_strict = h['old_block']
        actual_old_block_count_strict = len(old_block_lines_strict)

        if strict_checked_pos + actual_old_block_count_strict <= len(final_lines_with_endings):
            file_slice_strict = final_lines_with_endings[strict_checked_pos : strict_checked_pos + actual_old_block_count_strict]
            if old_block_lines_strict:
                normalized_file_slice_strict = [normalize_line_for_comparison(line) for line in file_slice_strict]
                normalized_old_block_strict = [normalize_line_for_comparison(line) for line in old_block_lines_strict]
                if normalized_file_slice_strict == normalized_old_block_strict:
                    strict_ok = True
                    logger.debug(f"Hunk #{hunk_idx}: strict match at pos={strict_checked_pos}")
                else:
                    logger.debug(f"Hunk #{hunk_idx}: strict match failed at pos={strict_checked_pos}")
            elif not old_block_lines_strict: # Empty old block
                 logger.debug(f"Hunk #{hunk_idx}: old_block is empty => strict match not possible")
        # --- End Inlined ---

        if strict_ok:
            remove_pos = strict_checked_pos # Assign if strict match OK
            logger.debug(f"Hunk #{hunk_idx}: Using strict match position {remove_pos}")
        elif not strict_ok and h.get('removed_lines') and len(h['old_block']) < h.get('old_count', 0) * 0.5:
            # Truncated diff: old_block has fewer lines than old_count claims.
            # The old_block may not match as a block, but we can find the removed
            # lines near the expected position and do a targeted replacement.
            removed = h['removed_lines']
            normalized_removed = [normalize_line_for_comparison(line) for line in removed]
            search_start = max(0, initial_pos - 10)
            search_end = min(len(final_lines_with_endings) - len(removed) + 1, initial_pos + h.get('old_count', 20) + 10)
            for sp in range(search_start, search_end):
                file_slice = [normalize_line_for_comparison(final_lines_with_endings[sp + j]) for j in range(len(removed))]
                if file_slice == normalized_removed:
                    remove_pos = sp
                    # Override old_block and new_lines to just the changed lines
                    # so removal/insertion counts are correct
                    h['old_block'] = removed
                    h['old_count'] = len(removed)
                    h['new_lines'] = h.get('added_lines', [])
                    h['new_count'] = len(h['new_lines'])
                    logger.info(f"Hunk #{hunk_idx}: Truncated diff - found removed lines at pos {sp}, using targeted replacement")
                    break
            if remove_pos == -1:
                logger.debug(f"Hunk #{hunk_idx}: Truncated diff - could not find removed lines near expected position, falling through to fuzzy")
        if remove_pos == -1 and not strict_ok:
            # A whitespace-only context line the file does not have makes the
            # old side longer than the text it describes, so no window of
            # len(old_block) lines can match (and none exists at all when the
            # hunk spans the file).  Match with such lines left out.  After the
            # truncated-diff replacement above, which touches only the changed
            # lines and so needs no context to match.
            phantom_pos = reconcile_phantom_blank_context(
                h, final_lines_with_endings, initial_pos, normalize_line_for_comparison)
            if phantom_pos is not None:
                logger.warning(
                    f"Hunk #{hunk_idx}: {h['phantom_context_dropped']} blank context line(s) "
                    f"are not in the file; matched at pos={phantom_pos} without them")
                strict_ok = True
                remove_pos = phantom_pos

        if remove_pos == -1 and not strict_ok:
            # --- Inlined try_fuzzy_match ---
            fuzzy_initial_pos_search = initial_pos # Use the initially calculated pos to search around
            fuzzy_best_ratio = 0.0
            logger.debug(f"Hunk #{hunk_idx}: Attempting fuzzy near line {fuzzy_initial_pos_search}")

            # Prepare normalized lines for fuzzy matching
            normalized_final_lines_fuzzy = [normalize_line_for_comparison(line) for line in final_lines_with_endings]
            normalized_old_block_fuzzy = [normalize_line_for_comparison(line) for line in h['old_block']]
            
            # Check if this is a whitespace-only change
            from ..application.whitespace_handler import is_whitespace_only_diff
            whitespace_only = is_whitespace_only_diff(h)
            
            # Use fuzzy matching to find the best position
            
            # The diff header's new-side start encodes cumulative-deletion
            # drift: after earlier hunks delete lines, this hunk's true
            # location sits near new_start-1, which can fall outside the
            # radius around the (under-counted) initial position. Pass it as
            # a secondary search center so a perfect match there is found
            # without the expensive full-file fallback. Defensive .get: not
            # every corrected/synthetic hunk carries new_start.
            secondary_pos = (h['new_start'] - 1) if h.get('new_start') else None
            fuzzy_best_pos, fuzzy_best_ratio = find_best_chunk_position(
                normalized_final_lines_fuzzy, normalized_old_block_fuzzy,
                fuzzy_initial_pos_search, secondary_pos=secondary_pos
            )
            
            # Store fuzzy ratio in hunk for later use
            h['fuzzy_ratio'] = fuzzy_best_ratio
            
            logger.debug(f"Hunk #{hunk_idx}: fuzzy_best_pos={fuzzy_best_pos}, fuzzy_initial_pos_search={fuzzy_initial_pos_search}, ratio={fuzzy_best_ratio:.3f}")
            
            # Validate fuzzy match doesn't delete wrong context
            # Check for duplicate blocks that could cause ambiguous matching
            should_be_conservative = False
            if fuzzy_best_pos is not None and abs(fuzzy_best_pos - fuzzy_initial_pos_search) >= 3:
                # Check if the old_block appears multiple times in the file
                block_occurrences = []
                for search_pos in range(len(normalized_final_lines_fuzzy) - len(normalized_old_block_fuzzy) + 1):
                    file_slice = normalized_final_lines_fuzzy[search_pos:search_pos + len(normalized_old_block_fuzzy)]
                    if file_slice == normalized_old_block_fuzzy:
                        block_occurrences.append(search_pos)
                
                # If block appears multiple times, validate we're targeting the right one
                if len(block_occurrences) > 1:
                    logger.warning(f"Hunk #{hunk_idx}: Found {len(block_occurrences)} identical blocks at positions {block_occurrences}")
                    
                    # Verify the fuzzy match position is actually one of the occurrences
                    if fuzzy_best_pos not in block_occurrences:
                        logger.error(f"Hunk #{hunk_idx}: Fuzzy match at {fuzzy_best_pos} doesn't match any exact occurrence. Rejecting to prevent corruption.")
                        msg = f"Hunk #{hunk_idx} => fuzzy match would delete wrong context (ambiguous blocks)"
                        hunk_failures.append((msg, {"hunk": hunk_idx, "position": fuzzy_best_pos, "occurrences": block_occurrences}))
                        continue
                    
                    # CRITICAL: Check if multiple occurrences are equally close to expected position
                    # This indicates truly ambiguous context where we can't reliably choose
                    closest_occurrence = min(block_occurrences, key=lambda p: abs(p - fuzzy_initial_pos_search))
                    closest_distance = abs(closest_occurrence - fuzzy_initial_pos_search)
                    
                    # Find all occurrences within the same distance (equally good matches)
                    equally_close = [pos for pos in block_occurrences 
                                    if abs(pos - fuzzy_initial_pos_search) == closest_distance]
                    
                    # Reject if offset is very large (>100 lines) - too ambiguous
                    if closest_distance > 100:
                        logger.error(f"Hunk #{hunk_idx}: Closest match is {closest_distance} lines away (>100). "
                                   f"Too ambiguous to safely apply.")
                        msg = f"Hunk #{hunk_idx} => closest match >100 lines away (too ambiguous)"
                        hunk_failures.append((msg, {
                            "hunk": hunk_idx,
                            "expected_position": fuzzy_initial_pos_search,
                            "closest_distance": closest_distance,
                            "reason": "Closest match is >100 lines away - too ambiguous"
                        }))
                        continue
                    
                    if len(equally_close) > 1:
                        logger.error(f"Hunk #{hunk_idx}: Found {len(equally_close)} equally close matches at positions {equally_close}. "
                                   f"Context is too ambiguous to safely apply. Expected position was {fuzzy_initial_pos_search}.")
                        msg = f"Hunk #{hunk_idx} => context matches multiple locations equally (ambiguous context)"
                        hunk_failures.append((msg, {
                            "hunk": hunk_idx, 
                            "expected_position": fuzzy_initial_pos_search,
                            "equally_close_matches": equally_close,
                            "reason": "Cannot reliably disambiguate between multiple identical matches"
                        }))
                        continue
                    
                    # Use the occurrence closest to expected position
                    if fuzzy_best_pos != closest_occurrence:
                        logger.warning(f"Hunk #{hunk_idx}: Adjusting fuzzy match from {fuzzy_best_pos} to closest occurrence {closest_occurrence}")
                        fuzzy_best_pos = closest_occurrence
                        should_be_conservative = True
            
            if should_be_conservative:
                fuzzy_best_pos = fuzzy_initial_pos_search
                fuzzy_best_ratio = 0.8
            

            # Store fuzzy match results for later use in indentation adaptation
            hunk_fuzzy_ratio = fuzzy_best_ratio  # Store for use in indentation adaptation
            
            # Special handling for whitespace-only changes
            if whitespace_only and (fuzzy_best_ratio < MIN_CONFIDENCE or fuzzy_best_pos is None):
                logger.info(f"Hunk #{hunk_idx}: Detected whitespace-only change, using specialized handling")
                fuzzy_best_pos = fuzzy_initial_pos_search
                fuzzy_best_ratio = 0.9  # High confidence for whitespace changes
                hunk_fuzzy_ratio = fuzzy_best_ratio
            if fuzzy_best_ratio < MIN_CONFIDENCE and is_whitespace_only_change(h['old_block'], h['new_lines']):
                logger.info(f"Hunk #{hunk_idx}: Detected whitespace-only change, using specialized handling")
                fuzzy_best_pos = fuzzy_initial_pos_search
                fuzzy_best_ratio = 0.9  # High confidence for whitespace changes
                hunk_fuzzy_ratio = fuzzy_best_ratio
            
            # --- End Inlined ---

            min_confidence = MIN_CONFIDENCE
            if fuzzy_best_pos is not None and fuzzy_best_ratio >= min_confidence:
                offset_diff = abs(fuzzy_best_pos - fuzzy_initial_pos_search)
                max_allowed_offset = get_max_offset()  # Use configurable MAX_OFFSET
                # Context-anchored hunks (frontend-synthesized "@@ -1,N +1,M @@
                # ZIYA_NOPOS ..." headers) carry a placeholder start line, so the
                # offset from that placeholder to the real match is meaningless.
                # Exclude them from the MAX_OFFSET gate so they flow into the
                # verification path below and are located purely by context.
                if offset_diff > max_allowed_offset and not h.get('synthesized_pos'):
                    msg = f"Hunk #{hunk_idx} => large offset ({offset_diff} > {max_allowed_offset}) found at pos {fuzzy_best_pos + 1}, skipping."
                    logger.error(msg)
                    hunk_failures.append((msg, {"hunk": hunk_idx, "offset": offset_diff}))
                    continue # Skip hunk
                else:
                    # --- Inlined Fuzzy Verification ---
                    logger.debug(f"Hunk #{hunk_idx}: Verifying content at fuzzy pos={fuzzy_best_pos}")
                    slice_start_fuzzy = max(0, fuzzy_best_pos)
                    slice_end_fuzzy = min(len(final_lines_with_endings), slice_start_fuzzy + len(h['old_block']))
                    fuzzy_file_slice_verify = final_lines_with_endings[slice_start_fuzzy:slice_end_fuzzy]
                    normalized_fuzzy_file_slice_verify = [normalize_line_for_comparison(line) for line in fuzzy_file_slice_verify]
                    normalized_old_block_verify = [normalize_line_for_comparison(line) for line in h['old_block']]

                    # Relaxed verification for incorrect hunk offsets
                    # If the content doesn't match exactly, try to find a better match nearby
                    h['_context_mismatch'] = False
                    if normalized_fuzzy_file_slice_verify != normalized_old_block_verify:
                        logger.warning(f"Hunk #{hunk_idx}: Initial verification failed at {fuzzy_best_pos}, trying relaxed verification")
                        
                        # Try to find a better match within a wider range
                        found_match = False
                        search_range = 30  # Search 30 lines before and after
                        best_match_pos = fuzzy_best_pos
                        best_match_ratio = fuzzy_best_ratio
                        
                        for offset in range(-search_range, search_range + 1):
                            test_pos = fuzzy_best_pos + offset
                            if test_pos < 0 or test_pos + len(h['old_block']) > len(final_lines_with_endings):
                                continue
                                
                            test_slice = final_lines_with_endings[test_pos:test_pos + len(h['old_block'])]
                            normalized_test_slice = [normalize_line_for_comparison(line) for line in test_slice]
                            
                            # Check if this is a better match than what we have
                            match_count = sum(1 for a, b in zip(normalized_test_slice, normalized_old_block_verify) if a == b)
                            match_ratio = match_count / len(normalized_old_block_verify) if normalized_old_block_verify else 0
                            
                            # Only accept if it's better than our current best AND meets minimum threshold
                            if match_ratio > best_match_ratio and match_ratio > 0.75:
                                logger.info(f"Hunk #{hunk_idx}: Found better match at position {test_pos} with ratio {match_ratio:.2f} (previous: {best_match_ratio:.2f})")
                                best_match_pos = test_pos
                                best_match_ratio = match_ratio
                                found_match = True
                        
                        if found_match:
                            remove_pos = best_match_pos
                            fuzzy_match_applied = True
                        elif best_match_ratio > 0.75:
                            # Use the original fuzzy position if it's good enough
                            logger.info(f"Hunk #{hunk_idx}: Using original fuzzy position {fuzzy_best_pos} with ratio {best_match_ratio:.2f}")
                            remove_pos = fuzzy_best_pos
                            found_match = True
                            fuzzy_match_applied = True
                            h['_context_mismatch'] = True
                        
                        if not found_match:
                            # LAST RESORT: If we still can't find a match but we're confident about the position,
                            # try to apply the change anyway at the fuzzy position
                            
                            # Special case: For pure addition hunks with malformed line numbers, use lower threshold
                            is_pure_addition_with_malformed_lines = (
                                len(h['removed_lines']) == 0 and  # Pure addition
                                h['old_start'] > len(final_lines_with_endings)  # Malformed line numbers
                            )
                            
                            if is_pure_addition_with_malformed_lines:
                                # Use lower threshold for malformed pure additions (like function_collision)
                                confidence_threshold = 0.4
                                logger.debug(f"Hunk #{hunk_idx}: Using lower confidence threshold for pure addition with malformed line numbers")
                            else:
                                # Use standard threshold for normal cases
                                confidence_threshold = 0.7
                            
                            if fuzzy_best_ratio > confidence_threshold:
                                # Special handling for pure additions with perfect fuzzy match at position 0
                                # This often indicates the fuzzy matching found the entire file content, but we only want to insert
                                is_pure_addition = len(h.get('removed_lines', [])) == 0 and len(h.get('added_lines', [])) > 0
                                if is_pure_addition and fuzzy_best_pos == 0 and fuzzy_best_ratio >= 0.99:
                                    # For pure additions with perfect match at position 0, this likely means
                                    # the fuzzy matcher found the entire file content. We need to find the correct insertion point.
                                    logger.warning(f"Hunk #{hunk_idx}: Pure addition with perfect match at position 0 - finding correct insertion point")
                                    
                                    # Look for the specific context where the addition should happen
                                    # Based on the diff context, find where the new line should be inserted
                                    insertion_point = -1
                                    
                                    # Get the context lines before the addition
                                    hunk_lines = h.get('lines', [])
                                    context_before_addition = []
                                    addition_line = None
                                    
                                    for line in hunk_lines:
                                        if line.startswith('+'):
                                            addition_line = line[1:]  # Remove the '+' prefix
                                            break
                                        elif line.startswith(' '):
                                            context_before_addition.append(line[1:])  # Remove the ' ' prefix
                                    
                                    if context_before_addition and addition_line:
                                        # Find where the last context line appears in the file
                                        last_context = context_before_addition[-1]
                                        for i, file_line in enumerate(final_lines_with_endings):
                                            if file_line.strip() == last_context.strip():
                                                insertion_point = i + 1  # Insert after this line
                                                break
                                    
                                    if insertion_point > 0:
                                        logger.info(f"Hunk #{hunk_idx}: Found correct insertion point at line {insertion_point}")
                                        
                                        # Check if the insertion point is an empty line that should be replaced
                                        if (insertion_point < len(final_lines_with_endings) and 
                                            final_lines_with_endings[insertion_point].strip() == ''):
                                            # Replace the empty line instead of inserting after it
                                            logger.info(f"Hunk #{hunk_idx}: Replacing empty line at position {insertion_point}")
                                            remove_pos = insertion_point
                                            actual_remove_count = 1  # Remove the empty line
                                            end_remove_pos = insertion_point + 1
                                            insert_pos = insertion_point
                                        else:
                                            # Insert after the context line
                                            remove_pos = insertion_point
                                            actual_remove_count = 0  # Don't remove any lines
                                            end_remove_pos = insertion_point
                                            insert_pos = insertion_point
                                        
                                        # Check if we have positional information for pure additions
                                        new_lines_is_addition = h.get('new_lines_is_addition', [])
                                        
                                        if new_lines_is_addition and len(new_lines_is_addition) == len(h['new_lines']):
                                            # Use new_lines with positional info - replace old_block with new_lines
                                            new_lines_with_endings = [line + dominant_ending for line in h['new_lines']]
                                            # Adjust to replace the old_block region
                                            actual_remove_count = len(h['old_block'])
                                            insert_pos = insertion_point - len(h['old_block']) + 1
                                            end_remove_pos = insertion_point + 1
                                            logger.info(f"Hunk #{hunk_idx}: Using new_lines_is_addition for insertion - replacing {actual_remove_count} lines with {len(new_lines_with_endings)} lines")
                                        else:
                                            # Fallback: Only insert the added lines, not the entire context
                                            new_lines_content = h.get('added_lines', [])
                                            new_lines_with_endings = []
                                            for line in new_lines_content:
                                                new_lines_with_endings.append(line + dominant_ending)
                                            logger.info(f"Hunk #{hunk_idx}: Using added_lines for insertion - inserting {len(new_lines_content)} lines")
                                        
                                        found_match = True
                                        
                                        # Skip duplicate detection for corrected pure insertions
                                        skip_duplicate_check = True
                                        
                                        # Apply the insertion immediately to avoid further processing
                                        logger.debug(f"Hunk #{hunk_idx}: Replacing/inserting at position {insert_pos}:{end_remove_pos}")
                                        final_lines_with_endings[insert_pos:end_remove_pos] = new_lines_with_endings
                                        verify_line_delta(hunk_idx, h, insert_pos, end_remove_pos, len(new_lines_with_endings))
                                        logger.info(f"Hunk #{hunk_idx}: Successfully applied corrected pure insertion")
                                        continue  # Skip the rest of the hunk processing
                                    else:
                                        # Fall back to standard fuzzy logic
                                        logger.warning(f"Hunk #{hunk_idx}: Could not find correct insertion point, using fuzzy position")
                                        remove_pos = fuzzy_best_pos
                                        found_match = True
                                        fuzzy_match_applied = True
                                else:
                                    # Standard fuzzy matching logic - context doesn't match well
                                    logger.warning(f"Hunk #{hunk_idx}: Forcing application at fuzzy position {fuzzy_best_pos} with ratio {fuzzy_best_ratio:.2f} (threshold: {confidence_threshold})")
                                    remove_pos = fuzzy_best_pos
                                    found_match = True
                                    # Mark this as a fuzzy match for surgical application
                                    fuzzy_match_applied = True
                                    # Mark context mismatch for content-based fallback
                                    h['_context_mismatch'] = True
                            else:
                                logger.error(f"Hunk #{hunk_idx}: Fuzzy match found at {fuzzy_best_pos}, but content doesn't match old_block. Skipping.")
                                failure_info = {
                                    "status": "error",
                                    "type": "fuzzy_verification_failed",
                                    "hunk": hunk_idx,
                                    "position": fuzzy_best_pos,
                                    "confidence": fuzzy_best_ratio # Use the ratio from fuzzy match
                                }
                                hunk_failures.append((f"Fuzzy match verification failed for Hunk #{hunk_idx}", failure_info))
                                continue # Skip applying this hunk as verification failed
                    else:
                        remove_pos = fuzzy_best_pos # Assign remove_pos HERE if fuzzy OK and verified
                        logger.debug(f"Hunk #{hunk_idx}: Using fuzzy match position {remove_pos}")
                    # --- End Inlined ---
            else:
                # Fuzzy match failed or confidence too low
                diag = _build_low_confidence_diagnostic(
                    hunk_idx, h, final_lines_with_endings,
                    fuzzy_initial_pos_search, fuzzy_best_ratio,
                )
                msg = (
                    f"Hunk #{hunk_idx} => low confidence match "
                    f"(ratio={fuzzy_best_ratio:.2f}, cause={diag['likely_cause']}, "
                    f"{diag['matching_lines']}/{diag['expected_lines']} context lines match "
                    f"at candidate line {diag['best_candidate_position'] + 1}), skipping. "
                    f"Hint: {diag['hint']}"
                )
                logger.error(msg)
                failure_info = {
                    "status": "error",
                    "type": "low_confidence",
                    "hunk": hunk_idx,
                    "confidence": fuzzy_best_ratio,
                    "diagnostic": diag,
                }
                hunk_failures.append((msg, failure_info))
                continue # Skip applying this hunk

        # --- Apply Hunk ---
        if remove_pos == -1:
             logger.error(f"Hunk #{hunk_idx}: Failed to determine a valid application position. Skipping.")
             if not any(f[1]['hunk'] == hunk_idx for f in hunk_failures):
                  hunk_failures.append(("Position undetermined", {"hunk": hunk_idx}))
             continue

        # For pure deletions, we need special handling to preserve context lines
        is_pure_deletion = len(h.get('removed_lines', [])) > 0 and len(h.get('added_lines', [])) == 0
        
        if is_pure_deletion:
            # For pure deletions, we'll surgically remove only the deleted lines
            # Don't use new_lines which contains context with potentially wrong indentation
            new_lines_content = []  # No lines to add
            logger.debug(f"Hunk #{hunk_idx}: Pure deletion detected - will surgically remove {len(h['removed_lines'])} lines")
        else:
            # CRITICAL: Context lines should NEVER modify the target file.
            # Preserve original file content for context lines when there's an indentation mismatch.
            new_lines_is_addition = h.get('new_lines_is_addition', [])
            old_block = h.get('old_block', [])
            removed_lines = h.get('removed_lines', [])
            
            if new_lines_is_addition and len(new_lines_is_addition) == len(h['new_lines']) and old_block:
                # Build file indices for context lines in old_block
                # Context lines are those not in removed_lines (matched by position)
                removed_indices = set()
                removed_idx = 0
                for i, old_line in enumerate(old_block):
                    if removed_idx < len(removed_lines) and old_line == removed_lines[removed_idx]:
                        removed_indices.add(i)
                        removed_idx += 1
                
                # Build list of file indices for context lines
                context_file_indices = []
                for i in range(len(old_block)):
                    if i not in removed_indices:
                        context_file_indices.append(remove_pos + i)
                
                new_lines_content = []
                context_idx = 0
                has_indent_mismatch = False
                indent_adjustment = 0  # Adjustment for added lines when they differ from context
                
                # First pass: check if any context line has an indentation mismatch
                # Also track the last context line's indentation for added line adjustment
                temp_context_idx = 0
                last_context_diff_indent = None
                first_added_indent = None
                for i, (line, is_add) in enumerate(zip(h['new_lines'], new_lines_is_addition)):
                    if not is_add and temp_context_idx < len(context_file_indices):
                        file_idx = context_file_indices[temp_context_idx]
                        if file_idx < len(final_lines_with_endings):
                            file_line = final_lines_with_endings[file_idx].rstrip('\r\n')
                            if normalize_line_for_comparison(line) == normalize_line_for_comparison(file_line):
                                diff_indent = len(line) - len(line.lstrip())
                                file_indent = len(file_line) - len(file_line.lstrip())
                                if line.strip():
                                    last_context_diff_indent = diff_indent
                                    # Only check for mismatch on non-empty lines
                                    if diff_indent != file_indent:
                                        has_indent_mismatch = True
                                        break
                        temp_context_idx += 1
                    elif is_add and first_added_indent is None and line.strip():
                        first_added_indent = len(line) - len(line.lstrip())
                        # Stop after finding first added line - we have what we need
                        break
                
                # If no context mismatch but added lines differ from context, calculate adjustment
                if not has_indent_mismatch and last_context_diff_indent is not None and first_added_indent is not None:
                    if first_added_indent != last_context_diff_indent:
                        # Only adjust if difference is exactly 1 space - likely a typo
                        diff = last_context_diff_indent - first_added_indent
                        if abs(diff) == 1:
                            indent_adjustment = diff
                
                # The file's context is indented differently from the diff's
                # by one amount throughout (a diff written against a copy one
                # level shallower): the added lines move by that amount.
                _uniform_shift = None
                if has_indent_mismatch:
                    _ctx_diff = [l for l, a in zip(h['new_lines'], new_lines_is_addition) if not a]
                    _uniform_shift = usable_shift(indent_shift(
                        (l, final_lines_with_endings[fi])
                        for l, fi in zip(_ctx_diff, context_file_indices)
                        if fi < len(final_lines_with_endings)
                        and normalize_line_for_comparison(l)
                        == normalize_line_for_comparison(final_lines_with_endings[fi])),
                        h.get('added_lines', []))

                for i, (line, is_add) in enumerate(zip(h['new_lines'], new_lines_is_addition)):
                    if is_add:
                        # Added line - adjust indentation if needed
                        if indent_adjustment != 0 and line.strip():
                            current_indent = len(line) - len(line.lstrip())
                            # Only adjust if the line's indent matches the "wrong" pattern
                            # (i.e., it's at or relative to first_added_indent)
                            if first_added_indent is not None and current_indent >= first_added_indent:
                                new_indent = max(0, current_indent + indent_adjustment)
                                # Re-indent only: the line's own trailing
                                # whitespace is content, not indentation.
                                new_lines_content.append(' ' * new_indent + line.lstrip().rstrip('\r\n'))
                            else:
                                # Line already has correct indentation, don't adjust
                                new_lines_content.append(line)
                        elif has_indent_mismatch and line.strip():
                            new_lines_content.append(shift_line(line.rstrip('\r\n'), _uniform_shift))
                        else:
                            new_lines_content.append(line)
                    else:
                        # Context line - preserve from original file if indentation differs
                        if context_idx < len(context_file_indices):
                            file_idx = context_file_indices[context_idx]
                            if file_idx < len(final_lines_with_endings):
                                file_line = final_lines_with_endings[file_idx].rstrip('\r\n')
                                # Only preserve if content matches but indentation differs
                                if normalize_line_for_comparison(line) == normalize_line_for_comparison(file_line):
                                    diff_indent = len(line) - len(line.lstrip())
                                    file_indent = len(file_line) - len(file_line.lstrip())
                                    if diff_indent != file_indent:
                                        new_lines_content.append(file_line)
                                    else:
                                        new_lines_content.append(line)
                                else:
                                    new_lines_content.append(line)
                            else:
                                new_lines_content.append(line)
                            context_idx += 1
                        else:
                            new_lines_content.append(line)
            else:
                new_lines_content = h['new_lines']
        
        # Preserve original line endings from the file
        new_lines_with_endings = []
        for line in new_lines_content:
            # Use the dominant line ending for consistency
            new_lines_with_endings.append(line + dominant_ending)
            
        # Special handling for pure addition hunks (no removed lines) with malformed line numbers
        # Note: For empty files, old_start=1 is valid (line 1 of an empty file), so we need to be more careful
        if (len(h['removed_lines']) == 0 and 
            h['old_start'] > len(final_lines_with_endings) + 1 and  # Allow for off-by-one for empty files
            len(h['added_lines']) > 0):
            
            # Check for partial overlap first - some added lines may already exist
            from ..validation.validators import detect_partial_overlap
            if detect_partial_overlap(final_lines_with_endings, h):
                logger.info(f"Hunk #{hunk_idx}: Partial overlap detected in malformed line number case - only adding truly new lines")
                
                added_lines_only = h['added_lines']
                
                # Find which added lines already exist
                added_norm = [normalize_line_for_comparison(line) for line in added_lines_only]
                file_norm = [normalize_line_for_comparison(line) for line in final_lines_with_endings]
                
                # Find the first and last added lines that DON'T exist in the file
                first_new_idx = None
                last_new_idx = None
                for i, norm in enumerate(added_norm):
                    if not norm.strip():
                        continue
                    if norm not in file_norm:
                        if first_new_idx is None:
                            first_new_idx = i
                        last_new_idx = i
                
                if first_new_idx is None:
                    logger.info(f"Hunk #{hunk_idx}: All non-trivial added lines already exist - skipping")
                    continue
                
                # Include the truly new lines plus any empty lines between them
                end_idx = last_new_idx + 1
                if end_idx < len(added_lines_only) and not added_lines_only[end_idx].strip():
                    end_idx += 1
                
                truly_new_lines = added_lines_only[first_new_idx:end_idx]
                
                logger.info(f"Hunk #{hunk_idx}: {len(truly_new_lines)} truly new lines to add (indices {first_new_idx}-{end_idx-1})")
                
                # Find insertion point - BEFORE the first existing line that comes AFTER the truly new lines
                insert_pos = len(final_lines_with_endings)  # Default to end
                
                if end_idx < len(added_lines_only):
                    next_line_norm = normalize_line_for_comparison(added_lines_only[end_idx])
                    if next_line_norm.strip():
                        for i, line in enumerate(final_lines_with_endings):
                            if normalize_line_for_comparison(line) == next_line_norm:
                                insert_pos = i
                                logger.debug(f"Hunk #{hunk_idx}: Found insertion point at {insert_pos}")
                                break
                
                new_lines_with_endings = [line + dominant_ending for line in truly_new_lines]
                actual_remove_count = 0
                end_remove_pos = insert_pos
                new_lines_content = truly_new_lines
                
                logger.debug(f"Hunk #{hunk_idx}: Partial overlap - inserting {len(truly_new_lines)} lines at pos={insert_pos}")
            else:
                # This is the specific case of function_collision - pure addition with completely wrong line numbers
                # For pure additions, we only insert the added lines, not the entire new_lines
                # The new_lines contains context + additions, but context already exists in the file
                added_lines_only = h['added_lines']
                
                # Remove trailing empty line if it exists (to match expected output format)
                if added_lines_only and added_lines_only[-1] == '':
                    added_lines_only = added_lines_only[:-1]
                
                # Check if we need to add an empty line separator first
                # If the original file doesn't end with an empty line, add one
                needs_separator = True
                if len(final_lines_with_endings) > 0:
                    last_line = final_lines_with_endings[-1].strip()
                    if not last_line:  # Last line is already empty
                        needs_separator = False
                
                new_lines_with_endings = []
                
                # Add separator if needed
                if needs_separator:
                    new_lines_with_endings.append(dominant_ending)  # Empty line
                
                # Add the new function lines
                for line in added_lines_only:
                    new_lines_with_endings.append(line + dominant_ending)
                
                # For pure additions with malformed line numbers, insert at the end of the file
                actual_remove_count = 0
                insert_pos = len(final_lines_with_endings)
                end_remove_pos = insert_pos
                
                # Override new_lines_content to prevent standard application from using the full context
                new_lines_content = []
                if needs_separator:
                    new_lines_content.append('')  # Empty line
                new_lines_content.extend(added_lines_only)
                
                logger.debug(f"Hunk #{hunk_idx}: Pure addition with malformed line numbers - inserting at end of file")
        elif len(h['removed_lines']) == 0 and len(h['added_lines']) > 0:
            # Pure addition: use new_lines with is_addition tracking to preserve position
            new_lines_is_addition = h.get('new_lines_is_addition', [])
            old_block = h.get('old_block', [])
            
            # Check if old_block matches the file at remove_pos (with lenient trailing comma handling)
            context_matches = False
            if old_block and remove_pos + len(old_block) <= len(final_lines_with_endings):
                context_matches = True
                for i in range(len(old_block)):
                    file_line = final_lines_with_endings[remove_pos + i].rstrip('\r\n')
                    old_line = old_block[i]
                    # Lenient match: ignore trailing comma differences (common in JSON)
                    old_norm = normalize_line_for_comparison(old_line).rstrip(',')
                    file_norm = normalize_line_for_comparison(file_line).rstrip(',')
                    if old_norm != file_norm:
                        context_matches = False
                        break
            
            if context_matches and new_lines_is_addition and len(new_lines_is_addition) == len(h['new_lines']):
                # Context matches - use positional information: replace old_block with new_lines
                # BUT preserve original file content for context lines to avoid indentation corruption
                preserved_new_lines = []
                old_block_idx = 0
                # A diff written against a copy indented differently by one
                # amount throughout: its added lines move by that amount too.
                _shift = usable_shift(indent_shift(
                    (old_block[i], final_lines_with_endings[remove_pos + i])
                    for i in range(len(old_block))
                    if normalize_line_for_comparison(old_block[i])
                    == normalize_line_for_comparison(final_lines_with_endings[remove_pos + i])),
                    h['added_lines'])
                for i, (line, is_add) in enumerate(zip(h['new_lines'], new_lines_is_addition)):
                    if is_add:
                        # Added line - taken from the diff as written.  Only the
                        # newline comes off: an author's trailing space is part
                        # of the line (git apply keeps it; json_escape_sequence).
                        preserved_new_lines.append(shift_line(line.rstrip('\r\n'), _shift))
                    else:
                        # Context line - use original file's line to preserve exact content
                        file_idx = remove_pos + old_block_idx
                        if file_idx < len(final_lines_with_endings):
                            file_line = final_lines_with_endings[file_idx].rstrip('\r\n')
                            preserved_new_lines.append(file_line)
                        else:
                            preserved_new_lines.append(line)
                        old_block_idx += 1
                
                new_lines_with_endings = [line + dominant_ending for line in preserved_new_lines]
                
                # Replace the entire old_block region
                actual_remove_count = len(old_block)
                insert_pos = remove_pos
                end_remove_pos = remove_pos + actual_remove_count
            else:
                # The context does not match line for line.  Place the added
                # lines from the hunk's own structure when its old side can
                # be aligned with the file at the matched position; the
                # single-line searches below are for hunks it cannot map.
                _aligned_result = apply_hunk_by_alignment(
                    final_lines_with_endings, h, remove_pos,
                    normalize_line_for_comparison, dominant_ending)
                if _aligned_result is not None:
                    if _added_signature_present(final_lines_with_endings, h.get('added_lines', [])):
                        logger.warning(f"Hunk #{hunk_idx}: Added content signature already exists in file, skipping to avoid duplication")
                        continue
                    logger.info(f"Hunk #{hunk_idx}: Pure addition placed by aligning the hunk with the file at {remove_pos}")
                    final_lines_with_endings = _aligned_result
                    offset += len(h['added_lines'])
                    applied_hunks.append((h, remove_pos, len(old_block), len(old_block) + len(h['added_lines'])))
                    continue

                # Duplicate-trailing-line guard (low-information anchor fix).
                #
                # A common malformed-diff shape emits, as '+' additions, a trailing
                # run of lines that are byte-identical to lines already present in
                # the file (e.g. the author re-states an existing '# Extract all
                # diffs' line, or a closing '"""', as an added line). The generic
                # context_before search below then anchors on a low-information
                # duplicate line (a bare '"""' that occurs twice, a blank line, a
                # lone brace) and the gap-removal loop deletes the real lines in
                # between to "reach" context_after — silently dropping content from
                # what is supposed to be a pure addition, and frequently bisecting a
                # multi-line string so language validation (correctly) rejects the
                # result as an unterminated literal.
                #
                # If the tail of added_lines already exists as a contiguous block in
                # the file, treat that block as the anchor: insert only the
                # genuinely-new prefix immediately BEFORE it and remove nothing.
                _dup_added = h['added_lines']
                _norm_added = [normalize_line_for_comparison(l) for l in _dup_added]
                _file_norm = [
                    normalize_line_for_comparison(l.rstrip('\r\n'))
                    for l in final_lines_with_endings
                ]
                # Only treat a trailing duplicate run as an anchor when it sits at
                # the expected insertion point (remove_pos + len(old_block)). The
                # search window is deliberately tight: a duplicate run that matches
                # far downstream is almost certainly a coincidental match of
                # legitimate context that the normal context_before path will place
                # correctly. Firing on a distant match would hijack a working case
                # (and the normal path handles ordinary trailing context fine).
                _expected_ins = remove_pos + len(old_block)
                _dup_lo = max(0, _expected_ins - 2)
                _dup_hi = _expected_ins + 2
                _dup_handled = False
                # The hunk's own context below its additions.  File lines that
                # this context accounts for are not a restatement of the added
                # lines: a block ending in 'continue' and a blank line, added
                # above context that also holds 'continue' and a blank line,
                # lost those two lines to this guard.
                _last_add = max((i for i, a in enumerate(new_lines_is_addition) if a), default=-1)
                _ctx_below = [normalize_line_for_comparison(l)
                              for l in h['new_lines'][_last_add + 1:]] if new_lines_is_addition else []
                for _k in range(len(_norm_added), 0, -1):
                    _suffix = _norm_added[len(_norm_added) - _k:]
                    if not any(s.strip() for s in _suffix):
                        continue  # an all-blank suffix is not a meaningful anchor
                    if any(_ctx_below[i:i + _k] == _suffix for i in range(len(_ctx_below) - _k + 1)):
                        continue  # those file lines are the hunk's context
                    _found_at = -1
                    _hi = min(_dup_hi, len(_file_norm) - _k)
                    for _fi in range(_dup_lo, _hi + 1):
                        if _file_norm[_fi:_fi + _k] == _suffix:
                            _found_at = _fi
                            break
                    if _found_at != -1:
                        _prefix = _dup_added[:len(_dup_added) - _k]
                        if _prefix and any(p.strip() for p in _prefix):
                            insert_pos = _found_at
                            end_remove_pos = _found_at  # pure addition: remove nothing
                            new_lines_with_endings = [p + dominant_ending for p in _prefix]
                            _dup_handled = True
                            logger.debug(
                                f"Hunk #{hunk_idx}: Duplicate trailing run of {_k} line(s) "
                                f"already in file at {_found_at} (expected insertion "
                                f"{_expected_ins}); inserting {len(_prefix)} new line(s) "
                                f"before it, removing none")
                        break

                # Context doesn't match or no positional info - find insertion point based on surrounding context
                added_lines_only = h['added_lines']
                new_lines_with_endings = [line + dominant_ending for line in added_lines_only] if not _dup_handled else new_lines_with_endings
                
                # Find the context line BEFORE the addition in new_lines
                context_before = None
                context_after = None
                if not _dup_handled:
                  for i, (line, is_add) in enumerate(zip(h['new_lines'], new_lines_is_addition)):
                    if is_add:
                        # Found first added line - context_before is the previous non-added line
                        if i > 0:
                            context_before = h['new_lines'][i - 1]
                        # Find context_after (first non-added line after additions)
                        for j in range(i + 1, len(h['new_lines'])):
                            if not new_lines_is_addition[j]:
                                context_after = h['new_lines'][j]
                                break
                        break
                
                # Find insertion point by locating context_before in the file
                # Start searching from remove_pos to avoid finding wrong matches earlier in file
                if not _dup_handled:
                  # Default: the slot the hunk gives the first added line in
                  # the matched block (the old lines above it).  It used to
                  # be the end of the block, so an insertion whose context
                  # line above is not in the file as written landed below
                  # the hunk's whole old side.
                  insert_pos = remove_pos + len(old_block)
                  if True in new_lines_is_addition:
                      insert_pos = min(len(final_lines_with_endings), remove_pos + sum(
                          1 for a in new_lines_is_addition[:new_lines_is_addition.index(True)] if not a))
                  actual_remove_count = 0
                  if context_before:
                    context_before_norm = normalize_line_for_comparison(context_before)
                    # Search starting from remove_pos, not from beginning of file
                    search_start = max(0, remove_pos - 5)  # Allow small buffer for off-by-one
                    # Of the lines equal to context_before, the one nearest
                    # its own slot in the matched block.  The first hit from
                    # 5 lines above was an outer 'try:' 4 lines before the
                    # block, where the hunk's 'try:' was 3 lines into it.
                    _ctx_slot = remove_pos + max(
                        0, sum(1 for a in new_lines_is_addition[:new_lines_is_addition.index(True)] if not a) - 1)
                    _ctx_hits = [i for i in range(search_start, len(final_lines_with_endings))
                                 if normalize_line_for_comparison(final_lines_with_endings[i]) == context_before_norm]
                    _ctx_hits = sorted(_ctx_hits, key=lambda i: abs(i - _ctx_slot))[:1]
                    for i in _ctx_hits:
                        if normalize_line_for_comparison(final_lines_with_endings[i]) == context_before_norm:
                            # Found context_before - insert after it
                            insert_pos = i + 1
                            # Collapse only BLANK lines between context_before and
                            # context_after. A pure addition (removed_lines == 0)
                            # must never delete non-blank content, so stop at the
                            # first non-blank line rather than chasing context_after
                            # past real code (which would drop content and could
                            # bisect a multi-line string).
                            if context_after:
                                context_after_norm = normalize_line_for_comparison(context_after)
                                check_pos = insert_pos
                                while check_pos < len(final_lines_with_endings):
                                    check_line = final_lines_with_endings[check_pos].rstrip('\r\n')
                                    if normalize_line_for_comparison(check_line) == context_after_norm:
                                        actual_remove_count = check_pos - insert_pos
                                        break
                                    if check_line.strip():
                                        break  # never delete non-blank content in a pure addition
                                    check_pos += 1
                            logger.debug(f"Hunk #{hunk_idx}: Found context_before at {i}, inserting at {insert_pos}, removing {actual_remove_count} lines")
                            break
                
                  end_remove_pos = insert_pos + actual_remove_count
            
            # Check for duplicate content before skipping duplicate check
            added_lines_only = h.get('added_lines', [])
            if _added_signature_present(final_lines_with_endings, added_lines_only):
                logger.warning(f"Hunk #{hunk_idx}: Added content signature already exists in file, skipping to avoid duplication")
                continue
            
            # Skip duplicate check for pure additions (line-level duplicates)
            skip_duplicate_check = True
            
            logger.debug(f"Hunk #{hunk_idx}: Pure addition - inserting {len(added_lines_only)} lines after context at pos={insert_pos}")
            
            # Apply the pure addition and skip the rest of the hunk processing
            final_lines_with_endings[insert_pos:end_remove_pos] = new_lines_with_endings
            verify_line_delta(hunk_idx, h, insert_pos, end_remove_pos, len(new_lines_with_endings))
            continue
        else:
            # For all other hunks (with removals), use the standard logic
            # Special handling for pure deletions to preserve context
            if is_pure_deletion:
                # For pure deletions, identify which positions in old_block are removed lines
                # Then remove only those positions from the file
                removed_lines = h.get('removed_lines', [])
                old_block = h.get('old_block', [])
                
                # Build a map of which old_block indices should be removed
                removed_indices = set()
                removed_idx = 0
                for i, old_line in enumerate(old_block):
                    if removed_idx < len(removed_lines) and old_line == removed_lines[removed_idx]:
                        removed_indices.add(i)
                        removed_idx += 1
                
                # The position may be a fuzzy guess.  Deleting by index
                # there removed whatever line sat in the slot: after an
                # earlier hunk had replaced the line, a second hunk deleting
                # it took the replacement out and both were reported applied.
                _slots_hold_removed = all(
                    remove_pos + i < len(final_lines_with_endings)
                    and normalize_line_for_comparison(final_lines_with_endings[remove_pos + i])
                    == normalize_line_for_comparison(old_block[i])
                    for i in removed_indices)
                if not _slots_hold_removed or len(removed_indices) != len(removed_lines):
                    _aligned_result = apply_hunk_by_alignment(
                        final_lines_with_endings, h, remove_pos,
                        normalize_line_for_comparison, dominant_ending)
                    if _aligned_result is None:
                        _lost = next((old_block[i] for i in sorted(removed_indices)
                                      if remove_pos + i >= len(final_lines_with_endings)
                                      or normalize_line_for_comparison(final_lines_with_endings[remove_pos + i])
                                      != normalize_line_for_comparison(old_block[i])),
                                     removed_lines[0])
                        msg = (
                            f"Hunk #{hunk_idx} => the line it removes is not in the file at "
                            f"line {remove_pos + 1} ({_lost.strip()!r}), skipping. "
                            f"Hint: the diff was written against other content; regenerate it "
                            f"from the current file."
                        )
                        logger.error(msg)
                        hunk_failures.append((msg, {
                            "status": "error",
                            "type": "removed_lines_not_in_file",
                            "hunk": hunk_idx,
                            "position": remove_pos,
                            "confidence": h.get('fuzzy_ratio', 0.0),
                            "missing_removed_lines": [_lost],
                        }))
                        continue
                    final_lines_with_endings = _aligned_result
                    logger.info(f"Hunk #{hunk_idx}: Pure deletion applied by aligning the hunk with the file at {remove_pos}")
                    continue

                # Now remove only those positions from the file
                old_block_region_start = remove_pos
                result_lines = []
                for i in range(len(final_lines_with_endings)):
                    if i < old_block_region_start or i >= old_block_region_start + len(old_block):
                        # Outside the old_block region, keep the line
                        result_lines.append(final_lines_with_endings[i])
                    else:
                        # Inside old_block region, check if this position should be removed
                        old_block_idx = i - old_block_region_start
                        if old_block_idx not in removed_indices:
                            result_lines.append(final_lines_with_endings[i])
                
                final_lines_with_endings = result_lines
                logger.info(f"Hunk #{hunk_idx}: Pure deletion - surgically removed {len(removed_indices)} lines at positions {removed_indices}")
                
                # Skip the standard application since we already applied it
                continue
            
            # When old_count from header is larger than old_block AND would extend to EOF,
            # the diff is truncated - use old_count to remove to EOF
            old_count_from_header = h.get('old_count', len(h['old_block']))
            old_block_len = len(h['old_block'])
            truncation = old_count_from_header - old_block_len
            
            if old_count_from_header > old_block_len:
                # Check if using old_count would extend to or past EOF
                would_reach_eof = (remove_pos + old_count_from_header >= len(final_lines_with_endings))
                # Only use "remove to EOF" if the truncation is significant (more than 3 lines)
                # and we would actually reach EOF. This prevents incorrect removal for diffs
                # where the header count includes context lines.
                significant_truncation = (old_count_from_header - old_block_len) > 3
                if would_reach_eof and significant_truncation:
                    actual_remove_count = old_count_from_header
                    logger.info(f"Hunk #{hunk_idx}: Using old_count {old_count_from_header} to remove to EOF (old_block: {old_block_len})")
                else:
                    actual_remove_count = old_block_len
                    logger.info(f"Hunk #{hunk_idx}: Using old_block length {old_block_len} (old_count: {old_count_from_header}, truncation not significant)")
            else:
                actual_remove_count = old_block_len
            
            # The fuzzy matcher returns the position where it found the best match for the
            # truncated old_block. When truncation occurs, the diff parser has removed the
            # first N lines from old_block, so the fuzzy matcher is matching against incomplete
            # content.
            #
            # Empirically, we've observed that:
            # - High fuzzy ratio (>= 0.96): The match is very good, position is accurate
            # - Low fuzzy ratio (< 0.96) with significant truncation (>= 2 lines): The position
            #   appears to be offset and needs adjustment backwards by the truncation amount
            #
            # This heuristic is based on test case observations rather than deep understanding
            # of the fuzzy matching algorithm's behavior with truncated content.
            if fuzzy_match_applied and truncation >= 2:
                fuzzy_ratio = h.get('fuzzy_ratio', 1.0)
                if fuzzy_ratio < 0.96:
                    remove_pos -= truncation
                    # CWE-119 (PenPal #108): floor at 0. A crafted hunk header
                    # can inflate old_count (→ a huge `truncation`), driving
                    # remove_pos deeply negative; `insert_pos = remove_pos`
                    # below then wraps the slice from the END of the file and
                    # silently overwrites the wrong region while logging a
                    # normal apply. Mirror the max(0, ...) guard used
                    # elsewhere in this file (e.g. the strict/context paths).
                    remove_pos = max(0, remove_pos)
                    actual_remove_count = old_count_from_header
                    logger.info(f"Hunk #{hunk_idx}: Adjusted position by -{truncation} due to truncation (ratio={fuzzy_ratio:.3f})")
            
            end_remove_pos = min(remove_pos + actual_remove_count, len(final_lines_with_endings))
            insert_pos = remove_pos
            
            logger.debug(f"Hunk #{hunk_idx}: Standard hunk - removing {actual_remove_count} lines and inserting {len(new_lines_with_endings)} lines at pos={remove_pos}")
            logger.debug(f"Hunk #{hunk_idx}: Slice to remove: {repr(final_lines_with_endings[remove_pos:end_remove_pos])}")
            logger.debug(f"Hunk #{hunk_idx}: Lines to insert: {repr(new_lines_with_endings)}")

        logger.debug(f"Hunk #{hunk_idx}: Final application - pos={insert_pos}, remove_count={actual_remove_count}, insert_count={len(new_lines_with_endings)}")

        # --- Duplication Safety Check ---
        # Create a preview of what the content would look like after applying the hunk
        preview_lines = final_lines_with_endings.copy()
        preview_lines[insert_pos:end_remove_pos] = new_lines_with_endings
        preview_content = ''.join(preview_lines)
        original_content = ''.join(final_lines_with_endings)
        
        # Check for unexpected duplicates (skip if this is a corrected pure insertion)
        if not skip_duplicate_check:
            is_safe, duplicate_details = verify_no_duplicates(original_content, preview_content, insert_pos)
            if not is_safe:
                logger.warning(f"Hunk #{hunk_idx}: Detected unexpected duplicates that would be created by applying this hunk")
                logger.warning(f"Duplicate details: {duplicate_details}")
                
                # Add to failures and skip this hunk
                failure_info = {
                    "status": "error",
                    "type": "unexpected_duplicates",
                    "hunk": hunk_idx,
                    "position": insert_pos,
                    "duplicate_details": duplicate_details
                }
                hunk_failures.append((f"Unexpected duplicates detected for Hunk #{hunk_idx}", failure_info))
                continue
        else:
            logger.info(f"Hunk #{hunk_idx}: Skipping duplicate detection for corrected pure insertion")

        # --- Apply the hunk with intelligent indentation adaptation ---
        # Handle systematic indentation loss and indentation mismatches from fuzzy matching
        
        original_lines_to_replace = final_lines_with_endings[insert_pos:end_remove_pos]
        
        # BOUNDARY VERIFICATION: Fix wrong offset insertion issue
        # This must happen BEFORE indentation adaptation to ensure correct boundaries
        expected_old_block = h['old_block']
        boundary_corrected = False
        if (insert_pos == end_remove_pos and len(expected_old_block) > 0 and 
            len(h.get('removed_lines', [])) == 0 and len(h.get('added_lines', [])) > 0):
            
            # Search for the old_block content to find correct boundaries
            for pos in range(len(final_lines_with_endings) - len(expected_old_block) + 1):
                file_slice = final_lines_with_endings[pos:pos + len(expected_old_block)]
                normalized_file_slice = [normalize_line_for_comparison(line) for line in file_slice]
                normalized_old_block = [normalize_line_for_comparison(line) for line in expected_old_block]
                
                if normalized_file_slice == normalized_old_block:
                    insert_pos = pos
                    end_remove_pos = pos + len(expected_old_block)
                    
                    # Reconstruct new_lines_with_endings with full new_lines
                    new_lines_with_endings = []
                    for line in h['new_lines']:
                        new_lines_with_endings.append(line + dominant_ending)
                    boundary_corrected = True
                    break
        
        # Update original_lines_to_replace AFTER boundary verification
        original_lines_to_replace = final_lines_with_endings[insert_pos:end_remove_pos]
        
        # Check if we need indentation adaptation
        needs_indentation_adaptation = False
        adaptation_type = None
        
        # Skip indentation adaptation if there are removed lines - context lines exist
        has_removals = len(h.get('removed_lines', [])) > 0
        
        if not has_removals and len(new_lines_content) >= 1 and len(original_lines_to_replace) >= 1:
            # Analyze indentation patterns
            context_matches = 0
            total_content_lines = 0
            indentation_loss_count = 0
            indentation_mismatch_count = 0
            
            # Calculate average indentation in original and new content
            orig_indents = []
            new_indents = []
            
            for new_line in new_lines_content:
                new_content = new_line.strip()
                if new_content:
                    total_content_lines += 1
                    new_indent = len(new_line) - len(new_line.lstrip())
                    new_indents.append(new_indent)
                    
                    # Find matching content in original
                    for orig_line in original_lines_to_replace:
                        orig_content = orig_line.strip()
                        if orig_content and re.sub(r'\s+', ' ', orig_content) == re.sub(r'\s+', ' ', new_content):
                            context_matches += 1
                            orig_indent = len(orig_line) - len(orig_line.lstrip())
                            orig_indents.append(orig_indent)
                            
                            # Check for systematic indentation patterns
                            indent_diff = orig_indent - new_indent
                            if indent_diff == 1:
                                indentation_loss_count += 1
                            elif abs(indent_diff) > 4:  # Significant indentation mismatch
                                indentation_mismatch_count += 1
                            break
            
            # Determine adaptation strategy
            if (total_content_lines >= 3 and 
                context_matches >= max(2, total_content_lines * 0.6) and  # At least 60% context matches
                indentation_loss_count >= max(2, context_matches * 0.5)):  # At least 50% have 1-space loss
                needs_indentation_adaptation = True
                adaptation_type = "systematic_loss"
            elif (context_matches >= max(1, total_content_lines * 0.5) and  # At least 50% context matches
                  indentation_mismatch_count >= max(1, context_matches * 0.5) and  # Significant mismatches
                  orig_indents and new_indents):  # We have indentation data
                # This is likely a fuzzy match with indentation mismatch
                avg_orig_indent = sum(orig_indents) / len(orig_indents)
                avg_new_indent = sum(new_indents) / len(new_indents)
                
                # If the diff has much more indentation than the target, adapt it
                if avg_new_indent > avg_orig_indent + 8:  # Significant indentation difference
                    needs_indentation_adaptation = True
                    adaptation_type = "fuzzy_mismatch"
                    logger.info(f"Hunk #{hunk_idx}: Detected indentation mismatch - diff avg: {avg_new_indent:.1f}, target avg: {avg_orig_indent:.1f}")
        
        if needs_indentation_adaptation:
            # Apply with indentation adaptation
            corrected_new_lines = []
            
            if adaptation_type == "systematic_loss":
                # Systematic loss handling with context preservation
                for new_line in new_lines_content:
                    new_content = new_line.strip()
                    
                    if not new_content:
                        corrected_new_lines.append(new_line + dominant_ending)
                        continue
                    
                    # Look for matching content in original - if found, use original line exactly
                    found_original_line = None
                    for orig_line in original_lines_to_replace:
                        orig_content = orig_line.strip()
                        if orig_content and re.sub(r'\s+', ' ', orig_content) == re.sub(r'\s+', ' ', new_content):
                            found_original_line = orig_line
                            break
                    
                    if found_original_line is not None:
                        # This is a context line - use the exact original line
                        corrected_new_lines.append(found_original_line)
                    else:
                        # This is an addition - use the new line
                        corrected_new_lines.append(new_line + dominant_ending)
                        
            elif adaptation_type == "fuzzy_mismatch":
                # Adapt diff indentation to match target file's indentation style
                # For high-confidence fuzzy matches with structural differences, 
                # analyze the semantic intent of the diff
                
                if hunk_fuzzy_ratio > 0.9:  # Very high confidence
                    # For very high confidence matches, try to understand the semantic intent
                    old_block = h.get('old_block', [])
                    new_lines = h.get('new_lines', [])
                    
                    # Check if this is a removal operation (fewer new lines than old)
                    if len(new_lines) < len(old_block):
                        # This is likely a removal operation
                        # Find which lines from old_block are NOT in new_lines (these are being removed)
                        # Find which lines from old_block ARE in new_lines (these are being kept)
                        
                        lines_to_remove = []
                        lines_to_keep_content = []
                        
                        # Identify content that's being removed vs kept
                        for old_line in old_block:
                            old_content = old_line.strip()
                            if not old_content:
                                continue
                                
                            # Check if this content appears in the new_lines
                            found_in_new = False
                            for new_line in new_lines:
                                new_content = new_line.strip()
                                if new_content and re.sub(r'\s+', ' ', old_content) == re.sub(r'\s+', ' ', new_content):
                                    found_in_new = True
                                    lines_to_keep_content.append(old_content)
                                    break
                            
                            if not found_in_new:
                                lines_to_remove.append(old_content)
                        
                        logger.debug(f"Hunk #{hunk_idx}: Removal operation - keeping {len(lines_to_keep_content)} lines, removing {len(lines_to_remove)} lines")
                        
                        # Now apply this semantic transformation to the original lines
                        result_lines = []
                        skip_until_closing = None
                        
                        for orig_line in original_lines_to_replace:
                            orig_content = orig_line.strip()
                            should_keep = True
                            
                            # Check if this line should be removed based on semantic analysis
                            for remove_content in lines_to_remove:
                                # Use fuzzy matching to handle minor differences
                                similarity = difflib.SequenceMatcher(None, 
                                                                   re.sub(r'\s+', ' ', orig_content), 
                                                                   re.sub(r'\s+', ' ', remove_content)).ratio()
                                if similarity > 0.8:  # High similarity threshold
                                    should_keep = False
                                    logger.debug(f"Removing line due to semantic match: {repr(orig_content)}")
                                    
                                    # Special handling for container elements
                                    if orig_content.startswith('<div') and not orig_content.endswith('/>'):
                                        # This opens a container, we should skip until its closing tag
                                        skip_until_closing = '</div>'
                                    break
                            
                            # Handle skipping until closing tag
                            if skip_until_closing and orig_content == skip_until_closing:
                                should_keep = False
                                skip_until_closing = None
                                logger.debug(f"Removing closing tag: {repr(orig_content)}")
                            elif skip_until_closing:
                                should_keep = False
                                logger.debug(f"Skipping content inside container: {repr(orig_content)}")
                            
                            if should_keep:
                                result_lines.append(orig_line)
                        
                        corrected_new_lines = result_lines
                    else:
                        # Not a removal operation, use standard indentation adaptation
                        corrected_new_lines = []
                        for new_line in new_lines_content:
                            new_content = new_line.strip()
                            
                            if not new_content:
                                corrected_new_lines.append(new_line + dominant_ending)
                                continue
                            
                            # Find the best matching line in the original to determine target indentation
                            best_match_indent = None
                            best_match_ratio = 0.0
                            
                            for orig_line in original_lines_to_replace:
                                orig_content = orig_line.strip()
                                if orig_content:
                                    # Calculate content similarity
                                    content_ratio = difflib.SequenceMatcher(None, 
                                                                          re.sub(r'\s+', ' ', new_content), 
                                                                          re.sub(r'\s+', ' ', orig_content)).ratio()
                                    if content_ratio > best_match_ratio:
                                        best_match_ratio = content_ratio
                                        best_match_indent = orig_line[:len(orig_line) - len(orig_line.lstrip())]
                            
                            # If we found a good match, use its indentation
                            if best_match_indent is not None and best_match_ratio > 0.6:
                                corrected_new_lines.append(best_match_indent + new_content + dominant_ending)
                            else:
                                # Use common indentation from original
                                if original_lines_to_replace:
                                    indents = [len(line) - len(line.lstrip()) 
                                             for line in original_lines_to_replace if line.strip()]
                                    if indents:
                                        # Deterministic tie-break: pick most-common indent; on ties,
                                        # the one that appears earliest in the source (avoids
                                        # PYTHONHASHSEED-sensitive set iteration order).
                                        common_indent = max(set(indents), key=lambda v: (indents.count(v), -indents.index(v)))
                                        adapted_indent = ' ' * common_indent
                                        corrected_new_lines.append(adapted_indent + new_content + dominant_ending)
                                    else:
                                        corrected_new_lines.append(new_line + dominant_ending)
                                else:
                                    corrected_new_lines.append(new_line + dominant_ending)
                else:
                    # Lower confidence, use standard indentation adaptation
                    corrected_new_lines = []
                    for new_line in new_lines_content:
                        new_content = new_line.strip()
                        
                        if not new_content:
                            corrected_new_lines.append(new_line + dominant_ending)
                            continue
                        
                        # Use the most common indentation level in the original lines
                        if original_lines_to_replace:
                            indents = []
                            for orig_line in original_lines_to_replace:
                                if orig_line.strip():
                                    indent_len = len(orig_line) - len(orig_line.lstrip())
                                    indents.append(indent_len)
                            
                            if indents:
                                # Use the most common indentation level
                                # Deterministic tie-break (most-common, earliest-occurrence on ties).
                                common_indent = max(set(indents), key=lambda v: (indents.count(v), -indents.index(v)))
                                adapted_indent = ' ' * common_indent
                                corrected_new_lines.append(adapted_indent + new_content + dominant_ending)
                            else:
                                corrected_new_lines.append(new_line + dominant_ending)
                        else:
                            corrected_new_lines.append(new_line + dominant_ending)
            
            if corrected_new_lines:
                for i, line in enumerate(corrected_new_lines[:3]):
                    print(f"  Corrected line {i}: {repr(line[:60] if len(line) > 60 else line)}")
            
            final_lines_with_endings[insert_pos:end_remove_pos] = corrected_new_lines
            verify_line_delta(hunk_idx, h, insert_pos, end_remove_pos, len(corrected_new_lines))
            logger.info(f"Hunk #{hunk_idx}: Applied indentation adaptation ({adaptation_type})")
        else:
            # Standard application - check if we should use surgical approach for fuzzy matches
            if fuzzy_match_applied:
                # Only use surgical application for replacements, not pure additions
                has_removals = len(h.get('removed_lines', [])) > 0
                has_additions = len(h.get('added_lines', [])) > 0
                
                if has_removals and has_additions:
                    # Use surgical application to preserve context lines
                    logger.info(f"Hunk #{hunk_idx}: Using surgical application due to fuzzy matching")
                    try:
                        surgical_result = apply_surgical_changes(final_lines_with_endings, h, insert_pos)
                        # Check if surgical application actually made changes
                        if surgical_result != final_lines_with_endings:
                            final_lines_with_endings = surgical_result
                            logger.info(f"Hunk #{hunk_idx}: Successfully applied surgical changes")
                        else:
                            # Surgical didn't work - check if we have context mismatch
                            if h.get('_context_mismatch', False):
                                # Context mismatch: use content-based application to avoid corrupting context
                                logger.warning(f"Hunk #{hunk_idx}: Surgical made no changes with context mismatch, trying content-based")
                                content_result = apply_surgical_changes_by_content(final_lines_with_endings, h, insert_pos)
                                if content_result != final_lines_with_endings:
                                    final_lines_with_endings = content_result
                                    logger.info(f"Hunk #{hunk_idx}: Successfully applied content-based changes")
                                else:
                                    logger.warning(f"Hunk #{hunk_idx}: Content-based also made no changes, falling back to standard")
                                    # Idempotency guard: when both surgical and content-based
                                    # decline to make changes due to context mismatch, the hunk
                                    # is very likely already applied. Verify by checking whether
                                    # the hunk's added lines are already present (as a contiguous
                                    # block OR scattered among context) near insert_pos. If so,
                                    # skip the destructive standard fallback that would duplicate
                                    # content on a second apply.
                                    _added_lines_only = h.get('added_lines', [])
                                    if _added_lines_only and _added_block_already_present(
                                        final_lines_with_endings, _added_lines_only, insert_pos
                                    ):
                                        logger.info(
                                            f"Hunk #{hunk_idx}: Added lines already present near position {insert_pos}; "
                                            f"skipping standard fallback to preserve idempotency"
                                        )
                                        continue
                                    # The position is a fuzzy guess whose context does not
                                    # match, and a line the hunk removes is not in the file
                                    # anywhere near it.  Overwriting the slice here would
                                    # delete file lines the diff never names and rewrite
                                    # its context: fail the hunk instead.
                                    _missing_removed = _removed_lines_missing_near(
                                        final_lines_with_endings, h.get('removed_lines', []), insert_pos)
                                    if _missing_removed:
                                        msg = (
                                            f"Hunk #{hunk_idx} => the line it removes is not in the file near "
                                            f"line {insert_pos + 1} ({_missing_removed[0].strip()!r}) and its "
                                            f"context does not match (ratio={fuzzy_best_ratio:.2f}), skipping. "
                                            f"Hint: the diff was written against other content; regenerate it "
                                            f"from the current file."
                                        )
                                        logger.error(msg)
                                        hunk_failures.append((msg, {
                                            "status": "error",
                                            "type": "removed_lines_not_in_file",
                                            "hunk": hunk_idx,
                                            "position": insert_pos,
                                            "confidence": fuzzy_best_ratio,
                                            "missing_removed_lines": _missing_removed[:5],
                                        }))
                                        continue
                                    new_lines_with_endings = []
                                    for line in new_lines_content:
                                        new_lines_with_endings.append(line + dominant_ending)
                                    final_lines_with_endings[insert_pos:end_remove_pos] = new_lines_with_endings
                                    verify_line_delta(hunk_idx, h, insert_pos, end_remove_pos, len(new_lines_with_endings))
                            else:
                                logger.warning(f"Hunk #{hunk_idx}: Surgical application made no changes, falling back to standard")
                                # Fall back to standard application
                                new_lines_with_endings = []
                                for line in new_lines_content:
                                    new_lines_with_endings.append(line + dominant_ending)
                                final_lines_with_endings[insert_pos:end_remove_pos] = new_lines_with_endings
                                verify_line_delta(hunk_idx, h, insert_pos, end_remove_pos, len(new_lines_with_endings))
                    except Exception as e:
                        logger.warning(f"Hunk #{hunk_idx}: Surgical application failed ({str(e)}), falling back to standard")
                        # Fall back to standard application
                        new_lines_with_endings = []
                        for line in new_lines_content:
                            new_lines_with_endings.append(line + dominant_ending)
                        final_lines_with_endings[insert_pos:end_remove_pos] = new_lines_with_endings
                        verify_line_delta(hunk_idx, h, insert_pos, end_remove_pos, len(new_lines_with_endings))
                else:
                    logger.info(f"Hunk #{hunk_idx}: Skipping surgical application for pure addition/deletion, using standard approach")
                    # Use standard application for pure additions/deletions
                    # Don't reconstruct if we already set it in the pure addition block
                    is_pure_addition = len(h.get('removed_lines', [])) == 0 and len(h.get('added_lines', [])) > 0
                    if not is_pure_addition or len(new_lines_with_endings) == 0:
                        new_lines_with_endings = []
                        for line in new_lines_content:
                            new_lines_with_endings.append(line + dominant_ending)
                    final_lines_with_endings[insert_pos:end_remove_pos] = new_lines_with_endings
                    verify_line_delta(hunk_idx, h, insert_pos, end_remove_pos, len(new_lines_with_endings))
            else:
                # Standard application
                if not boundary_corrected:
                    # Only reconstruct if boundary verification didn't already correct it
                    new_lines_with_endings = []
                    
                    # EXPERIMENTAL: Try context preservation for simple cases
                    # Only if we have both added and removed lines (replacements)
                    has_additions = len(h.get('added_lines', [])) > 0
                    has_removals = len(h.get('removed_lines', [])) > 0
                    is_simple_replacement = has_additions and has_removals and len(h.get('old_block', [])) == len(new_lines_content)
                    
                    if is_simple_replacement:
                        # Preserve the file's own context lines (their exact
                        # whitespace) and take only '+' lines from the diff.
                        # The walk is driven by the hunk's raw diff markers so
                        # the old-side cursor advances for every ' ' and '-'
                        # line exactly as the diff states.  The previous
                        # version walked new_lines against old_block in
                        # lockstep, guessing from content which lines were
                        # additions and consuming at most one old line per
                        # '+'.  A hunk that adds one line and replaces two
                        # with one has equal old/new length (so it entered
                        # this branch) but misaligns by one: the trailing
                        # context was then copied from the wrong file line,
                        # keeping a removed line and dropping a kept one
                        # (kpop-chunnel.md, 2026-10-17).  Fall back to plain
                        # reconstruction when the raw markers do not account
                        # for old_block/new_lines exactly.
                        raw_markers = []
                        for raw_line in (h.get('lines') or []):
                            if raw_line.startswith('\\'):
                                continue
                            m = raw_line[:1]
                            if m not in ('+', '-', ' '):
                                m = ' ' if raw_line.strip() == '' else None
                            if m is not None:
                                raw_markers.append(m)
                        n_old = sum(1 for m in raw_markers if m in (' ', '-'))
                        n_new = sum(1 for m in raw_markers if m in (' ', '+'))
                        if raw_markers and n_old == len(h.get('old_block', [])) and n_new == len(new_lines_content):
                            old_idx = 0
                            new_idx = 0
                            for m in raw_markers:
                                if m == '-':
                                    old_idx += 1
                                    continue
                                new_line = new_lines_content[new_idx]
                                new_idx += 1
                                if m == ' ' and insert_pos + old_idx < len(final_lines_with_endings):
                                    # Context - preserve from file
                                    new_lines_with_endings.append(final_lines_with_endings[insert_pos + old_idx])
                                else:
                                    new_lines_with_endings.append(new_line if new_line.endswith('\n') else new_line + dominant_ending)
                                if m == ' ':
                                    old_idx += 1
                        else:
                            for line in new_lines_content:
                                new_lines_with_endings.append(line + dominant_ending)
                    else:
                        # Standard reconstruction for complex cases
                        for line in new_lines_content:
                            new_lines_with_endings.append(line + dominant_ending)
                            
                final_lines_with_endings[insert_pos:end_remove_pos] = new_lines_with_endings
                verify_line_delta(hunk_idx, h, insert_pos, end_remove_pos, len(new_lines_with_endings))

        # --- Update Offset ---
        # The actual number of lines removed might be different from actual_remove_count
        # if the end_remove_pos was clamped due to file length constraints
        actual_lines_removed = end_remove_pos - insert_pos
        net_change = len(new_lines_with_endings) - actual_lines_removed
        offset += net_change
        
        # Track this hunk application for future reference
        # Store the hunk, position where it was applied, lines removed, and lines added
        applied_hunks.append((h, insert_pos, actual_lines_removed, len(new_lines_with_endings)))
        
        if hunk_idx == 2:
            logger.info(f"Hunk #2 DEBUG: After application, file has {len(final_lines_with_endings)} lines")
            logger.info(f"Hunk #2 DEBUG: Line 23 (pos 22): {repr(final_lines_with_endings[22]) if len(final_lines_with_endings) > 22 else 'N/A'}")
            logger.info(f"Hunk #2 DEBUG: Line 24 (pos 23): {repr(final_lines_with_endings[23]) if len(final_lines_with_endings) > 23 else 'N/A'}")
            logger.info(f"Hunk #2 DEBUG: Line 25 (pos 24): {repr(final_lines_with_endings[24]) if len(final_lines_with_endings) > 24 else 'N/A'}")
        
        logger.debug(f"Hunk #{hunk_idx}: Applied. Lines removed: {actual_lines_removed}, lines added: {len(new_lines_with_endings)}, net change: {net_change}, new offset: {offset}")
        
        # Important: We don't need to modify the original hunks, as we're using the offset
        # when calculating the initial_pos for each hunk. This ensures that subsequent hunks
        # are applied at the correct position, taking into account the line changes from
        # previous hunks.

    # --- Final Newline Adjustment ---
    # Convert back to a single string for easier normalization
    final_content_str = "".join(final_lines_with_endings)
 
    # 1. Normalize all line endings to LF for consistency before final check
    normalized_content_str = final_content_str.replace('\r\n', '\n').replace('\r', '\n')
 
    # 2. Handle the final newline based on original state and diff intent
    last_hunk = hunks[-1] if hunks else None
    
    # Check if the diff has a "No newline at end of file" marker
    has_no_newline_marker = "No newline at end of file" in diff_content
    
    # For empty files, we need to be more careful about final newlines
    # If the original file was empty and had no final newline, and the diff doesn't
    # explicitly indicate "No newline at end of file", then the result should have a final newline
    if len(original_lines_with_endings) == 0:  # Empty file
        # For empty files, default to having a final newline unless explicitly marked otherwise
        should_have_final_newline = not has_no_newline_marker
    else:
        # For non-empty files, preserve the original behavior or respect the diff marker
        should_have_final_newline = original_had_final_newline and not has_no_newline_marker
    
    # Check if the last hunk has a missing newline marker
    if last_hunk and last_hunk.get('missing_newline'):
        logger.debug("Last hunk has missing newline marker, ensuring no final newline")
        should_have_final_newline = False
 
    # 3. Ensure correct final newline state and remove trailing blank lines
    if normalized_content_str: # Only process if not empty
        # Remove ALL trailing whitespace including newlines first
        normalized_content_str = normalized_content_str.rstrip()
        # Add back exactly one newline if it should have one
        if should_have_final_newline:
            normalized_content_str += '\n'
 
    # 4. Split back into lines (now with consistent LF endings)
    final_lines_normalized = normalized_content_str.splitlines(True) # Keep endings
 
    if hunk_failures:
        logger.error(f"Failed to apply {len(hunk_failures)} hunks.")

        # Full-file replacement fallback: when a single hunk covers the entire
        # file but fuzzy matching failed (e.g. hallucinated context lines or
        # wildly wrong line numbers), build the new content from the hunk's
        # context + addition lines. Require at least some confidence that the
        # hunk actually belongs to this file — otherwise a diff whose
        # old_block has no relation to the current content would clobber an
        # unrelated target file (e.g. applying a diff for one file against
        # another that merely shares a similar size).
        if len(hunks) == 1 and len(hunk_failures) == 1:
            h = hunks[0]
            h_old_count = h.get('old_count', 0)
            file_line_count = len(original_lines_with_endings)
            failure_detail = hunk_failures[0][1] if hunk_failures else {}
            failure_confidence = failure_detail.get('confidence', 0.0) or 0.0
            covers_whole_file = (
                h_old_count >= file_line_count * 0.9 or h_old_count > file_line_count
            )
            if covers_whole_file and failure_confidence >= 0.30:
                new_lines = h.get('new_lines', [])
                if new_lines:
                    logger.info(
                        f"Full-file replacement fallback: single hunk covers {h_old_count}/{file_line_count} lines, using {len(new_lines)} new lines (match confidence={failure_confidence:.2f})"
                    )
                    replacement = [line + dominant_ending if not line.endswith(('\n', '\r\n')) else line for line in new_lines]
                    return replacement
            elif covers_whole_file:
                logger.info(
                    f"Skipping full-file replacement fallback: match confidence {failure_confidence:.2f} below threshold 0.30"
                )

        # Determine overall status based on whether *any* changes were made before failure
        # This requires tracking if any hunk *was* successfully applied before a failure occurred.
        # For simplicity here, we assume if there are failures, it's at least partial if offset != 0 or list lengths differ.
        status_type = "error"
        if offset != 0 or len(final_lines_with_endings) != len(original_lines_with_endings):
             # Check if any hunk actually succeeded (this requires tracking success per hunk)
             # Simplified: assume partial if changes were made but failures occurred.
             status_type = "partial"

        raise PatchApplicationError(
            "Some hunks failed to apply during difflib stage",
            {
                "status": status_type,
                "failures": [{"message": msg, "details": details} for msg, details in hunk_failures],
                "partial_content": ''.join(final_lines_with_endings)
            }
        )

    logger.info(f"Successfully applied {len(hunks)} hunks using difflib for {file_path}")
    
    # Remove duplicate consecutive lines that application may have created by
    # duplicating a context line at an insertion seam.
    #
    # This pass MUST NOT delete adjacent-identical lines that were already
    # present in the source: repeated calls, repeated closing braces, repeated
    # imports, etc. are all legitimate and common.  A naive "collapse every
    # consecutive duplicate" scan silently corrupts such files by dropping a
    # real line far from any hunk (the pure-addition-at-EOF case in
    # tests/diff_test_cases/MRE_pure_add_eof_drops_upstream_dup, which dropped
    # one of two identical create(card_id="a") lines 47 lines above the hunk).
    #
    # So we budget removals per line value: preserve as many adjacent
    # duplicates as the ORIGINAL file had for that value, and only drop the
    # excess that this application introduced.  Erring toward preservation is
    # the safe direction — at worst we leave a spurious duplicate in place
    # rather than delete real content.
    from collections import Counter
    original_adjacent_dups: Counter = Counter()
    for j in range(len(original_lines_with_endings) - 1):
        line_j = original_lines_with_endings[j]
        if line_j == original_lines_with_endings[j + 1] and line_j.strip() != '':
            original_adjacent_dups[line_j] += 1

    preserved_dups: Counter = Counter()
    deduplicated_lines = []
    i = 0
    while i < len(final_lines_with_endings):
        deduplicated_lines.append(final_lines_with_endings[i])
        # Check if next line is identical (skip duplicates)
        while (i + 1 < len(final_lines_with_endings) and 
               final_lines_with_endings[i] == final_lines_with_endings[i + 1] and
               final_lines_with_endings[i].strip() != ''):  # Don't deduplicate blank lines
            value = final_lines_with_endings[i]
            if preserved_dups[value] < original_adjacent_dups.get(value, 0):
                # This adjacent duplicate existed in the source — keep it.
                preserved_dups[value] += 1
                deduplicated_lines.append(final_lines_with_endings[i + 1])
                i += 1
            else:
                # Excess duplicate introduced by application — drop it.
                logger.debug(f"Removing duplicate line at position {i + 1}: {repr(value)}")
                i += 1
        i += 1
    
    if len(deduplicated_lines) != len(final_lines_with_endings):
        logger.info(f"Removed {len(final_lines_with_endings) - len(deduplicated_lines)} duplicate lines")
        final_lines_with_endings = deduplicated_lines
    
    return final_lines_with_endings

def apply_diff_with_difflib(file_path: str, diff_content: str, skip_hunks: List[int] = None) -> str:
    """
    Apply a diff using difflib with special case handling.
    
    Args:
        file_path: Path to the file to modify
        diff_content: The diff content to apply
        skip_hunks: Optional list of hunk IDs to skip (already applied)
        
    Returns:
        The modified file content as a string
    """
    logger.info(f"Applying diff to {file_path} using difflib")
    
    # Initialize skip_hunks if not provided
    if skip_hunks is None:
        skip_hunks = []
    
    if skip_hunks:
        logger.info(f"Skipping already applied hunks: {skip_hunks}")
    
    # Read the file content
    with open(file_path, 'r', encoding='utf-8') as f:
        original_content = f.read()
        original_lines = original_content.splitlines(True)  # Keep line endings
    
    # Parse hunks
    hunks = list(parse_unified_diff_exact_plus(diff_content, file_path))
    if not hunks:
        logger.warning("No hunks parsed from diff content.")
        return original_content
    
    # Header/body count mismatches are rescued (not rejected) at parse time:
    # the parser overwrites old_count / new_count with body-derived values
    # and leaves a 'malformed_header' marker for diagnostics. Log once so the
    # repair is visible, then continue — positioning relies on content match,
    # not on the model's declared counts.
    malformed = [h for h in hunks if h.get('malformed_header')]
    if malformed:
        details = "; ".join(
            f"hunk #{h.get('number')}: {h['malformed_header']}" for h in malformed
        )
        logger.warning(
            f"Rescuing {len(malformed)} malformed hunk(s) by trusting body over header: {details}"
        )

    
    # Check if all hunks are already applied
    all_already_applied = True
    for hunk in hunks:
        if hunk.get('number') not in skip_hunks:
            # Check if this hunk is already applied anywhere in the file
            hunk_applied = False
            from ..validation.validators import is_hunk_already_applied, detect_malformed_state
            _malformed = detect_malformed_state(original_lines, hunk)
            from ..validation.validators import normalize_line_for_comparison
            _file_normalized = [normalize_line_for_comparison(l) for l in original_lines]
            for pos in range(len(original_lines) + 1):
                if is_hunk_already_applied(original_lines, hunk, pos, _malformed=_malformed, _file_normalized=_file_normalized):
                    hunk_applied = True
                    logger.info(f"Hunk #{hunk.get('number')} is already applied at position {pos}")
                    break
            
            if not hunk_applied:
                all_already_applied = False
                break
    
    # For pure additions (like import statements), check if the exact content exists
    # in the file before marking as already applied
    if all_already_applied:
        for hunk in hunks:
            if hunk.get('number') not in skip_hunks:
                # Count the number of removed lines
                removed_line_count = sum(1 for line in hunk.get('old_block', []) if line.startswith('-'))
                
                # If this is a pure addition (no lines removed)
                if removed_line_count == 0:
                    # Get the added content
                    added_lines = []
                    for line in hunk.get('new_block', []):
                        if line.startswith('+'):
                            added_lines.append(line[1:])
                    
                    # Check if the exact added content exists anywhere in the file
                    added_content = "\n".join([normalize_line_for_comparison(line) for line in added_lines])
                    file_content = "\n".join([normalize_line_for_comparison(line) for line in original_lines])
                    
                    # If the exact added content doesn't exist in the file, it's not already applied
                    if added_content not in file_content:
                        logger.debug(f"Pure addition not found in file content")
                        all_already_applied = False
                        break
    
    if all_already_applied:
        logger.info("All hunks already applied, returning original content")
        raise PatchApplicationError("All hunks already applied", {"type": "already_applied"})
    
    # Try to apply the diff using the hybrid forced mode
    try:
        return ''.join(apply_diff_with_difflib_hybrid_forced(file_path, diff_content, original_lines, skip_hunks))
    except Exception as e:
        error_str = str(e)[:300] + "..." if len(str(e)) > 300 else str(e)
        logger.error(f"Error applying diff with hybrid forced mode: {error_str}")
        raise PatchApplicationError(f"Failed to apply diff: {error_str}", {"type": "application_failed"})
