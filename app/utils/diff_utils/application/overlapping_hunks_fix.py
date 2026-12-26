"""
Fix for overlapping hunks issue in difflib application.

This module provides functions to detect and merge overlapping hunks
to prevent data corruption during patch application.
"""

import logging
from typing import List, Dict, Any, Optional, Tuple

logger = logging.getLogger(__name__)

def detect_overlapping_hunks(hunks: List[Dict[str, Any]]) -> List[List[int]]:
    """
    Detect groups of overlapping hunks.
    
    Args:
        hunks: List of parsed hunks
        
    Returns:
        List of lists, where each inner list contains indices of overlapping hunks
    """
    overlap_groups = []
    processed = set()
    
    for i, hunk1 in enumerate(hunks):
        if i in processed:
            continue
            
        # Start a new overlap group with this hunk
        current_group = [i]
        processed.add(i)
        
        # Find all hunks that overlap with any hunk in the current group
        changed = True
        while changed:
            changed = False
            for j, hunk2 in enumerate(hunks):
                if j in processed:
                    continue
                    
                # Check if hunk2 overlaps with any hunk in current_group
                for group_idx in current_group:
                    if hunks_overlap(hunks[group_idx], hunk2):
                        current_group.append(j)
                        processed.add(j)
                        changed = True
                        break
        
        # Only add groups with more than one hunk (actual overlaps)
        if len(current_group) > 1:
            overlap_groups.append(current_group)
    
    return overlap_groups

def hunks_overlap(hunk1: Dict[str, Any], hunk2: Dict[str, Any]) -> bool:
    """
    Check if two hunks overlap in their line ranges.
    
    Args:
        hunk1, hunk2: Parsed hunks to check
        
    Returns:
        True if the hunks overlap
    """
    # Get the line ranges for each hunk
    start1 = hunk1['old_start']
    end1 = start1 + hunk1['old_count'] - 1
    
    start2 = hunk2['old_start'] 
    end2 = start2 + hunk2['old_count'] - 1
    
    # Check for overlap: ranges overlap if start1 <= end2 and start2 <= end1
    overlaps = start1 <= end2 and start2 <= end1
    
    logger.debug(f"Checking overlap: Hunk1 [{start1}-{end1}] vs Hunk2 [{start2}-{end2}] = {overlaps}")
    
    return overlaps

def fix_overlapping_hunks(hunks: List[Dict[str, Any]], original_file_content: str = None) -> List[Dict[str, Any]]:
    """
    Fix overlapping hunks by merging them into coherent changes.
    
    This is the main entry point for the overlapping hunks fix.
    
    Args:
        hunks: List of parsed hunks
        original_file_content: Optional original file content to ensure correct old_block reconstruction
        
    Returns:
        List of hunks with overlapping ones merged
    """
    if len(hunks) <= 1:
        return hunks
    
    # Detect overlapping groups
    overlap_groups = detect_overlapping_hunks(hunks)
    
    if not overlap_groups:
        logger.debug("No overlapping hunks detected")
        return hunks
    
    logger.info(f"Detected {len(overlap_groups)} overlapping hunk groups")
    
    # Create the result list
    result_hunks = []
    processed_indices = set()
    
    # Add merged hunks for each overlap group.  A group that cannot be merged
    # (a hunk's old side is not in the file as written, or two hunks change
    # the same lines differently) is left as separate hunks: each is then
    # located and applied, or refused, by itself.
    for group in overlap_groups:
        merged_hunk = merge_overlapping_hunks(hunks, group, original_file_content)
        if merged_hunk is None:
            logger.info(f"Overlapping hunks {group} cannot be merged; leaving them separate")
            continue
        result_hunks.append(merged_hunk)
        processed_indices.update(group)
    
    # Add non-overlapping hunks
    for i, hunk in enumerate(hunks):
        if i not in processed_indices:
            result_hunks.append(hunk)
    
    # Sort by old_start to maintain order
    result_hunks.sort(key=lambda h: h['old_start'])
    
    logger.info(f"Fixed overlapping hunks: {len(hunks)} -> {len(result_hunks)} hunks")
    
    return result_hunks

def _locate_old_block(file_lines: List[str], old_block: List[str], header_start: int) -> Optional[int]:
    """0-based index where ``old_block`` is in the file, or None.

    The header's position is used when the block is there.  Model-written
    headers are often off by a line or more, so otherwise the block is looked
    for in the whole file and the match nearest the header is taken.
    """
    n = len(old_block)
    if n == 0:
        # "-N,0": the hunk inserts after line N.
        return max(0, min(header_start, len(file_lines)))
    want = [l.rstrip() for l in old_block]
    have = [l.rstrip() for l in file_lines]
    at = header_start - 1
    if 0 <= at and have[at:at + n] == want:
        return at
    best = None
    for pos in range(0, len(have) - n + 1):
        if have[pos] == want[0] and have[pos:pos + n] == want:
            if best is None or abs(pos - at) < abs(best - at):
                best = pos
    return best


def _hunk_edits(hunk: Dict[str, Any], pos: int) -> Optional[List[Tuple[int, int, Tuple[str, ...]]]]:
    """A hunk as edits on file line indices: ``(start, end, replacement)``
    replaces file lines ``[start, end)``; ``start == end`` is an insertion
    before line ``start``.  None when the hunk's diff lines do not add up to
    its old side."""
    edits: List[Tuple[int, int, Tuple[str, ...]]] = []
    cursor = pos
    start = None
    added: List[str] = []
    n_old = 0

    def flush():
        nonlocal start, added
        if start is not None:
            edits.append((start, cursor, tuple(added)))
        start, added = None, []

    for line in hunk.get('lines', []):
        if line.startswith('\\'):
            continue
        if line.startswith('+'):
            if start is None:
                start = cursor
            added.append(line[1:])
        elif line.startswith('-'):
            if start is None:
                start = cursor
            cursor += 1
            n_old += 1
        else:
            flush()
            cursor += 1
            n_old += 1
    flush()
    if n_old != len(hunk.get('old_block', [])):
        return None
    return edits


def _combine_edits(per_hunk: List[List[Tuple[int, int, Tuple[str, ...]]]]
                   ) -> Optional[List[Tuple[int, int, Tuple[str, ...]]]]:
    """All hunks' edits as one ordered list, or None on a conflict.

    The same edit made by two hunks is kept once.  Two different insertions
    at one place are both kept, in the order the hunks give them.  Two hunks
    that remove the same line, or an insertion inside lines another hunk
    removes, cannot both be honoured: that is a conflict.
    """
    edits: List[Tuple[int, int, Tuple[str, ...]]] = []
    for hunk_edits in per_hunk:
        for e in hunk_edits:
            if e not in edits:
                edits.append(e)
    replacements = [e for e in edits if e[1] > e[0]]
    for i, (s1, e1, _r1) in enumerate(replacements):
        for (s2, e2, _r2) in replacements[i + 1:]:
            if s1 < e2 and s2 < e1:
                return None
    for (s, e, _r) in edits:
        if s == e and any(rs < s < re_ for (rs, re_, _x) in replacements):
            return None
    # Stable: at one position an insertion comes before a replacement that
    # starts there, and insertions keep the hunks' order.
    order = {id(e): i for i, e in enumerate(edits)}
    return sorted(edits, key=lambda e: (e[0], 0 if e[0] == e[1] else 1, order[id(e)]))


def merge_overlapping_hunks(hunks: List[Dict[str, Any]], overlap_indices: List[int], original_file_content: str = None) -> Optional[Dict[str, Any]]:
    """
    Merge a group of overlapping hunks into a single coherent hunk.

    Each hunk is first found in the file by its own old side (the header's
    line number is only where to look first), then turned into edits on file
    line numbers; the group's edits are combined and applied once to the
    region of the file they span.

    The merge used to take the region from the header line numbers and to
    splice each hunk's whole new side over it in turn.  With a header one
    line off, the region was not the lines the hunks were written against,
    and of two hunks over the same lines the second splice overwrote the
    first: lines were dropped and others duplicated, and the result was
    reported as applied.

    Args:
        hunks: List of all hunks
        overlap_indices: Indices of hunks to merge
        original_file_content: The file the hunks apply to

    Returns:
        A single merged hunk, or None when the group cannot be merged: a
        hunk's old side is not in the file, or two hunks change the same
        lines differently.  The caller then keeps the hunks separate.
    """
    if len(overlap_indices) == 1:
        return hunks[overlap_indices[0]]

    if original_file_content is None:
        logger.warning("No original file content provided; overlapping hunks are not merged")
        return None

    file_lines = original_file_content.split('\n')

    located = []
    for idx in overlap_indices:
        hunk = hunks[idx]
        pos = _locate_old_block(file_lines, hunk.get('old_block', []), hunk['old_start'])
        if pos is None:
            logger.info(f"Hunk #{hunk.get('number', idx + 1)}: old side not found in the file; not merging")
            return None
        edits = _hunk_edits(hunk, pos)
        if edits is None:
            logger.info(f"Hunk #{hunk.get('number', idx + 1)}: diff lines do not match its old side; not merging")
            return None
        located.append((pos, idx, edits))

    # File order; hunks at one place keep the order the diff gave them.
    located.sort(key=lambda t: (t[0], hunks[t[1]].get('number', t[1]), t[1]))
    sorted_indices = [idx for _pos, idx, _e in located]

    logger.info(f"Merging overlapping hunks: {sorted_indices}")

    combined = _combine_edits([e for _pos, _idx, e in located])
    if combined is None:
        logger.info(f"Hunks {sorted_indices} change the same lines differently; not merging")
        return None

    first_hunk = hunks[sorted_indices[0]]
    region_start = min(pos for pos, _idx, _e in located)
    region_end = max(pos + len(hunks[idx].get('old_block', [])) for pos, idx, _e in located)
    merged_old_start = region_start + 1
    merged_old_count = region_end - region_start
    merged_old_block = file_lines[region_start:region_end]

    merged_new_lines: List[str] = []
    cursor = region_start
    for (start, end, replacement) in combined:
        merged_new_lines.extend(file_lines[cursor:start])
        merged_new_lines.extend(replacement)
        cursor = max(cursor, end)
    merged_new_lines.extend(file_lines[cursor:region_end])

    all_additions = []
    all_removals = []
    for idx in sorted_indices:
        for addition in hunks[idx].get('added_lines', []):
            if addition not in all_additions:
                all_additions.append(addition)
        for removal in hunks[idx].get('removed_lines', []):
            if removal not in all_removals:
                all_removals.append(removal)

    merged_new_start = first_hunk['new_start'] + (merged_old_start - first_hunk['old_start'])

    # Create the merged hunk with all required fields
    merged_hunk = {
        'old_start': merged_old_start,
        'old_count': merged_old_count,
        'new_start': merged_new_start,
        'new_count': len(merged_new_lines),
        'old_block': merged_old_block,
        'new_lines': merged_new_lines,
        'removed_lines': all_removals,
        'added_lines': all_additions,
        'number': first_hunk.get('number', 1),
        'merged_from': sorted_indices,

        # Add missing fields that difflib application expects
        'old_lines': merged_old_count,
        'original_hunk': first_hunk.get('original_hunk', first_hunk.get('number', 1)),
        'header': f"@@ -{merged_old_start},{merged_old_count} +{merged_new_start},{len(merged_new_lines)} @@",
    }

    # The raw diff lines of the merged hunk
    merged_hunk['lines'] = ['-' + line for line in merged_old_block] + ['+' + line for line in merged_new_lines]

    logger.info(f"Created merged hunk: old_start={merged_old_start}, old_count={merged_old_count}, "
                f"new_count={len(merged_new_lines)}, merged_from={sorted_indices}")
    logger.debug(f"Merged old_block ({len(merged_old_block)} lines): {[line.strip()[:50] for line in merged_old_block]}")
    logger.debug(f"Merged new_lines ({len(merged_new_lines)} lines): {[line.strip()[:50] for line in merged_new_lines]}")

    return merged_hunk
