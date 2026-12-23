"""
Utilities for parsing diff files.
"""

import os
import re
from typing import List, Dict, Optional, Any, Tuple

from app.utils.logging_utils import logger
from ..core.exceptions import PatchApplicationError
from ..core.utils import normalize_escapes

# CWE-119 (PenPal #108): a hunk header's line count is attacker-controllable
# (it comes straight from the `@@ -s,COUNT +s,COUNT @@` header). A value far
# larger than any real source file is malformed or hostile and, left
# unclamped, feeds out-of-bounds slice arithmetic in the applier. No real
# diff hunk spans anywhere near this many lines, so clamping is loss-free
# for legitimate input.
_MAX_HUNK_LINE_COUNT = 1_000_000

# Roots that indicate a path was absolute before git folded its leading
# slash into the a/ b/ prefix. Git encodes the target path *inside* that
# prefix, and the prefix swallows a leading '/': a file at
# '/Users/x/y.py' appears as '+++ b/Users/x/y.py', indistinguishable from a
# project-relative 'Users/x/y.py' except by convention. Keep this list in
# sync with restoreLeadingSlash() in frontend/src/utils/diffUtils.ts so the
# diff viewer and every apply site agree on the same path.
_ABSOLUTE_PATH_ROOTS: Tuple[str, ...] = (
    'Users/', 'home/', 'opt/', 'var/', 'usr/', 'tmp/', 'etc/', 'srv/', 'private/',
    # Home directories on Amazon cloud desktops (/local/home/<user>).  Two
    # components, so a project's own top-level local/ directory is not caught.
    'local/home/',
)


def restore_leading_slash(path: str) -> str:
    """Re-attach the leading slash git strips from an absolute diff path.

    The author's expressed target must survive the round-trip: a path written
    as absolute has to be recognized as absolute on the way back out. That
    decision is made from the fixed root allowlist above, NOT from
    os.path.exists(): keying on disk state made the restored path depend on
    unrelated files, and -- fatally for new-file creation -- never restored
    the slash for a target that does not exist yet, so it got silently nested
    under the project root instead of created where it was asked for.

    A path already absolute, empty, or not matching a known root is returned
    unchanged.
    """
    if not path or path.startswith('/'):
        return path
    return '/' + path if path.startswith(_ABSOLUTE_PATH_ROOTS) else path

def _decide_backtick_escaping_from_file(diff_text: str, file_content: str) -> Optional[str]:
    """Decide preserve-vs-unescape for backslash-backtick sequences by
    checking the diff against the target file's actual content.

    A diff's context (' ') and removal ('-') lines must exist in the file,
    so any such line containing a backslash-backtick is direct evidence:
      - if the line matches the file verbatim, the file genuinely contains
        backslash-backtick (e.g. a template-literal escape) -> 'preserve'
      - if it matches only after replacing backslash-backtick with a real
        backtick, the escaping is transport-layer artifact -> 'unescape'

    Returns 'preserve', 'unescape', or None when the file gives no signal
    (no matching lines, or conflicting evidence) — callers then fall back
    to the content heuristics.  Matching is per whole line (rstripped) so
    an incidental substring can't vote.
    """
    _bt = chr(96)           # backtick character
    _esc = chr(92) + _bt    # backslash + backtick
    file_lines = {l.rstrip() for l in file_content.splitlines()}
    escaped_matches = 0
    unescaped_matches = 0
    for line in diff_text.splitlines():
        if line.startswith(('--- ', '+++ ', 'diff ', 'index ', '@@')):
            continue
        if line.startswith(('-', ' ')) and _esc in line:
            body = line[1:].rstrip()
            if body in file_lines:
                escaped_matches += 1
            elif body.replace(_esc, _bt) in file_lines:
                unescaped_matches += 1
    if escaped_matches and not unescaped_matches:
        return 'preserve'
    if unescaped_matches and not escaped_matches:
        return 'unescape'
    return None


def unescape_backticks_from_llm(text: str, file_content: Optional[str] = None) -> str:
    """Unescape backticks that were escaped for LLM context.
    
    Only unescape \\` when it's NOT part of a JavaScript/TypeScript template literal escape.
    In template literals, \\` is used to include a literal backtick.
    Multiple consecutive \\` (like \\`\\`\\`) represent literal backticks and should be preserved.

    When ``file_content`` (the target file's current content) is provided,
    the preserve-vs-unescape decision is grounded in the file itself via
    _decide_backtick_escaping_from_file — the diff's context/removal lines
    must exist in the file, so they disambiguate transport escaping from
    genuine backslash-backtick content.  The content heuristics below only
    apply when the file gives no signal.
    """
    # File-grounded fast path: when the caller supplies the target file's
    # content, context/removal lines settle the question directly and the
    # content heuristics below (which are non-local: whether one line is
    # unescaped can depend on unrelated lines elsewhere in the diff) are
    # skipped entirely.
    _bt0 = chr(96)
    _esc0 = chr(92) + _bt0
    if file_content is not None and _esc0 in text:
        decision = _decide_backtick_escaping_from_file(text, file_content)
        if decision == 'preserve':
            return text
        if decision == 'unescape':
            return text.replace(_esc0, _bt0)
        # None -> no signal from the file; fall through to heuristics.

    # Guard: when the only difference between a diff's removed and added
    # lines is the backslash-escaping itself, the backslash-backticks in
    # the '-' lines are genuine file content the diff intends to change
    # (e.g. fixing stray ` sequences in a markdown doc). Unescaping the
    # whole diff would collapse the hunk into a no-op (removal becomes
    # identical to addition), so preserve the text as-is.
    _bt = chr(96)           # backtick character
    _esc = chr(92) + _bt    # backslash + backtick
    if _esc in text:
        old_lines, new_lines = [], []
        for line in text.splitlines():
            if line.startswith(('--- ', '+++ ')):
                continue
            if line.startswith('-'):
                old_lines.append(line[1:])
            elif line.startswith('+'):
                new_lines.append(line[1:])
        if old_lines and old_lines != new_lines:
            if ([l.replace(_esc, _bt) for l in old_lines]
                    == [l.replace(_esc, _bt) for l in new_lines]):
                return text

    # Check if we have multiple consecutive escaped backticks (e.g., \\`\\`\\`)
    # This pattern indicates literal backticks in code, not LLM escaping
    if '\\`\\`' in text:
        return text
    
    # Otherwise, unescape backticks from LLM
    return text.replace('\\`', '`')

def extract_target_file_from_diff(diff_content: str) -> Optional[str]:
    """
    Extract the target file path from a git diff.
    Returns None if no valid target file path is found.
    
    Args:
        diff_content: The diff content to parse
        
    Returns:
        The target file path, or None if not found
    """
    if not diff_content:
        return None

    # Detect file deletion: when +++ is /dev/null, the meaningful path
    # is the source (the file being deleted), not the target.
    lines = diff_content.splitlines()
    is_deletion = any(
        line.strip() == '+++ /dev/null'
        for line in lines[:10]
    )
    if is_deletion:
        for line in lines:
            if line.startswith('--- a/'):
                return restore_leading_slash(line[6:])
            if line.startswith('diff --git'):
                if ' a/' in line:
                    a_part = line.split(' a/', 1)[1]
                    if ' b/' in a_part:
                        return restore_leading_slash(a_part.split(' b/')[0])
                    return restore_leading_slash(a_part)
        return None

    # Priority 1: +++ header — the canonical target path.
    # Scanned separately because diff --git (line 0) and --- a/ (line 1)
    # appear before +++ b/ (line 2) and would preempt it in a single pass.
    for line in lines:
        if line.startswith('+++ b/'):
            # restore_leading_slash re-attaches the '/' git stripped from an
            # absolute target (deterministically, by root allowlist) so the
            # extracted path matches what the diff viewer shows.
            return restore_leading_slash(line[6:])

        if line.startswith('+++ ') and not line.startswith('+++ b/') and not line.startswith('+++ /dev/null'):
            return line[4:].strip()

    # Priority 2: --- a/ header (for diffs without +++ b/, e.g. truncated diffs)
    for line in lines:
        if line.startswith('--- a/'):
            return restore_leading_slash(line[6:])

    # Priority 3: diff --git header as last resort
    for line in lines:
        if line.startswith('diff --git'):
            parts = line.split(' b/', 1)
            if len(parts) > 1:
                return restore_leading_slash(parts[1])

    return None

def split_combined_diff(diff_content: str) -> List[str]:
    """
    Split a combined diff containing multiple files into individual file diffs.
    Returns a list of individual diff strings.
    
    Args:
        diff_content: The combined diff content
        
    Returns:
        A list of individual diff strings
    """
    logger.debug(f"split_combined_diff input first 10 lines:\n{diff_content.splitlines()[:10]}")
    
    if not diff_content:
        return []
    
    # Check if the diff already has diff --git lines
    has_diff_git_lines = bool(re.search(r'(?m)^diff --git ', diff_content))
    
    if has_diff_git_lines:
        # Split on diff --git lines
        parts = re.split(r'(?m)^diff --git ', diff_content)
        
        # First part might be empty or contain header info
        if parts and not parts[0].strip():
            parts.pop(0)
            
        # Reconstruct the individual diffs
        diffs = []
        for part in parts:
            if part.strip():
                # Fix malformed headers by ensuring proper format
                fixed_part = 'diff --git ' + part
                logger.debug(f"split_combined_diff reconstructed diff first 10 lines:\n{fixed_part.splitlines()[:10]}")
                
                # Check if the diff header is properly formatted
                lines = fixed_part.splitlines()
                if len(lines) >= 3:
                    # Check if we already have a +++ line and its position
                    plus_line_index = None
                    for i, line in enumerate(lines[:5]):  # Check first 5 lines to be safe
                        if line.startswith('+++ '):
                            plus_line_index = i
                            break
                    
                    has_plus_line = plus_line_index is not None
                    
                    # Ensure the header has proper file paths
                    if not (lines[0].startswith('diff --git') and 
                           (lines[1].startswith('--- ') or lines[1].startswith('--- a/')) and
                           has_plus_line):
                        
                        # Try to extract file paths from the diff --git line
                        match = re.match(r'diff --git a/(.*) b/(.*)', lines[0])
                        if match:
                            file_path = match.group(1)
                            # Fix the header lines
                            if not lines[1].startswith('--- '):
                                lines[1] = f'--- a/{file_path}'
                            
                            # Only add +++ line if it doesn't exist
                            if not has_plus_line:
                                # Find where to insert the +++ line
                                if len(lines) > 2:
                                    # Insert after the --- line
                                    new_lines = lines[:2] + [f'+++ b/{file_path}'] + lines[2:]
                                    fixed_part = '\n'.join(new_lines)
                            # If +++ line exists but is not in the right position, don't modify it
                            
                            logger.debug(f"split_combined_diff fixed header first 10 lines:\n{fixed_part.splitlines()[:10]}")
                
                diffs.append(fixed_part)
    else:
        # This is a simple diff without diff --git lines
        # Just return the original content as a single diff
        diffs = [diff_content]
        
    return diffs

def parse_unified_diff(diff_content: str) -> List[Dict[str, Any]]:
    """
    Parse a unified diff format and extract hunks with their content.
    If we can't parse anything, we return an empty list.
    
    Args:
        diff_content: The diff content to parse
        
    Returns:
        A list of dictionaries representing hunks
    """
    if not diff_content:
        return []
    
    # Unescape backticks that were escaped for LLM context
    diff_content = unescape_backticks_from_llm(diff_content)
        
    hunks = []
    current_hunk = None
    
    for line in diff_content.splitlines():
        if line.startswith('@@ '):
            # Start of a new hunk
            if current_hunk:
                hunks.append(current_hunk)
                
            # Parse the hunk header
            match = re.match(r'^@@ -(\d+),(\d+) \+(\d+),(\d+) @@', line)
            if match:
                old_start = int(match.group(1))
                old_count = int(match.group(2))
                # CWE-119 (PenPal #108) defense-in-depth: a hunk header count
                # far larger than any real file is malformed/hostile and can
                # drive out-of-bounds slice math downstream. Clamp it to a
                # plausible ceiling rather than trusting the header verbatim.
                if old_count > _MAX_HUNK_LINE_COUNT:
                    logger.warning(f"Clamping implausible old_count {old_count} to {_MAX_HUNK_LINE_COUNT}")
                    old_count = _MAX_HUNK_LINE_COUNT
                new_start = int(match.group(3))
                new_count = int(match.group(4))
                
                current_hunk = {
                    'old_start': old_start,
                    'old_count': old_count,
                    'new_start': new_start,
                    'new_count': new_count,
                    'header': line,
                    'content': []
                }
        elif current_hunk is not None:
            current_hunk['content'].append(line)
            
    # Add the last hunk
    if current_hunk:
        hunks.append(current_hunk)
        
    return hunks

def strip_leading_dotslash(path: str) -> str:
    """
    Strip leading ./ from a path.
    
    Args:
        path: The path to strip
        
    Returns:
        The path without leading ./
    """
    if path.startswith('./'):
        return path[2:]
    return path

def parse_unified_diff_exact_plus(diff_content: str, target_file: str) -> List[Dict[str, Any]]:
    """
    Parse a unified diff format and extract hunks with their content.
    If we can't parse anything, we return an empty list.
    
    This version handles embedded diff markers correctly by using a more robust parsing approach.
    
    Args:
        diff_content: The diff content to parse
        target_file: The target file path
        
    Returns:
        A list of dictionaries representing hunks
    """
    # Unescape backticks that were escaped for LLM context.  Ground the
    # preserve-vs-unescape decision in the target file's actual content
    # when the file exists (context/removal lines must match the file, so
    # they disambiguate transport escaping from genuine backslash-backtick
    # content).  Missing/unreadable file -> heuristics-only, as before.
    _target_content = None
    try:
        if target_file and os.path.isfile(target_file):
            with open(target_file, 'r', encoding='utf-8', errors='replace') as _f:
                _target_content = _f.read()
    except OSError:
        _target_content = None
    diff_content = unescape_backticks_from_llm(diff_content, file_content=_target_content)
    
    logger.debug(f"parse_unified_diff_exact_plus input diff first 10 lines:\n{diff_content.splitlines()[:10]}")
    lines = diff_content.splitlines()
    logger.debug(f"Parsing diff with {len(lines)} lines:\n{diff_content}")
    hunks = []
    current_hunk = None
    in_hunk = False
    skip_file = True
    seen_hunks = set()

    from app.context import get_project_root
    rel_path = os.path.relpath(target_file, get_project_root())
    rel_path = strip_leading_dotslash(rel_path)

    i = 0
    while i < len(lines):
        line = lines[i]
        logger.debug(f"parse_unified_diff_exact_plus => line[{i}]: {line!r}")

        if line.startswith('diff --git'):
            i += 1
            continue
            
        # Skip diff header lines, but deduplicate +++ lines
        if line.startswith(('--- ', '+++ ')) and (i == 0 or lines[i-1] != line):
            # Skip diff header lines, but only outside of hunks
            # This is important for handling embedded diff markers in content
            if not in_hunk:
                i += 1
                continue

        # Handle index lines and other git metadata
        if line.startswith('index ') or line.startswith('new file mode ') or line.startswith('deleted file mode '):
            i += 1
            continue

        if line.startswith('@@ '):
            # If we were already in a hunk, finish processing it first
            if in_hunk and current_hunk:
                # Finalize the previous hunk
                hunk_key = (tuple(current_hunk['old_block']), tuple(current_hunk['new_lines']))
                if hunk_key not in seen_hunks:
                    seen_hunks.add(hunk_key)
                
            match = re.match(r'^@@ -(\d+)(?:,(\d+))? \+(\d+)(?:,(\d+))? @@(?:\s+Hunk #(\d+))?', line)
            hunk_num = int(match.group(5)) if match and match.group(5) else len(hunks) + 1
            if match:
                old_start = int(match.group(1))
                # old_start=0 is valid for new file diffs (@@ -0,0 +1,N @@)
                if old_start < 0:
                    logger.warning(f"Invalid hunk header - old_start ({old_start}) < 0")
                    old_start = 0

                # Use default of 1 for count if not specified
                old_count = int(match.group(2)) if match.group(2) else 1
                if old_count > _MAX_HUNK_LINE_COUNT:
                    logger.warning(f"Clamping implausible old_count {old_count} to {_MAX_HUNK_LINE_COUNT}")
                    old_count = _MAX_HUNK_LINE_COUNT

                new_start = int(match.group(3))
                new_count = int(match.group(4)) if match.group(4) else 1

                # Use original hunk number if present in header
                if match.group(5):
                    hunk_num = int(match.group(5))

                hunk = {
                    'old_start': old_start,
                    'old_count': old_count,
                    'new_start': new_start,
                    'new_count': new_count,
                    'number': hunk_num,
                    'lines': [],
                    'old_block': [],
                    'original_hunk': hunk_num,  # Store original hunk number
                    'new_lines': [],
                    'new_lines_is_addition': [],  # Track which new_lines are additions
                    'old_lines': old_count,     # Store old line count for patch application
                    'removed_lines': [],        # Track removed lines
                    'added_lines': [],          # Track added lines
                    'header': line,             # Store the original header
                    # ZIYA_NOPOS marks a frontend-synthesized header whose
                    # -old_start +new_start range is a 1-based placeholder
                    # (context-anchored diff). The MAX_OFFSET gate must be
                    # bypassed for these — locate purely by context.
                    'synthesized_pos': 'ZIYA_NOPOS' in line
                }

                # Start collecting content for this hunk
                in_hunk = True
                hunks.append(hunk)  # Add the hunk to our list immediately
                current_hunk = hunk

            i += 1
            continue

        if in_hunk:
            # Check if this line starts a new hunk (another @@ line) - this should end the current hunk
            if line.startswith('@@ '):
                # This will be handled by the @@ section above, so just end this hunk
                in_hunk = False
                if current_hunk:
                    # Check if this hunk is complete and unique
                    hunk_key = (tuple(current_hunk['old_block']), tuple(current_hunk['new_lines']))
                    if hunk_key not in seen_hunks:
                        seen_hunks.add(hunk_key)
                # Don't increment i here, let the @@ handler process this line
                continue
                
            # End of hunk reached if we see a line that doesn't start with ' ', '+', '-', or '\'
            # BUT we need to be more careful about what constitutes the end of a hunk
            if not line.startswith((' ', '+', '-', '\\')):
                # Check if this is actually the end of the diff content or just an empty line
                # Empty lines within a hunk should be treated as context lines
                if line.strip() == '':
                    # This is an empty line - treat it as a context line if we're still within the hunk bounds
                    if current_hunk:
                        current_hunk['lines'].append(line)
                        # Empty lines are context lines (should be in both old and new)
                        current_hunk['new_lines'].append('')
                        current_hunk['new_lines_is_addition'].append(False)
                        current_hunk['old_block'].append('')
                    i += 1
                    continue
                else:
                    # This is a non-diff line, end the hunk
                    in_hunk = False
                    if current_hunk:
                        # Check if this hunk is complete and unique
                        hunk_key = (tuple(current_hunk['old_block']), tuple(current_hunk['new_lines']))
                        if hunk_key not in seen_hunks:
                            seen_hunks.add(hunk_key)
                    i += 1
                    continue
                    
            if current_hunk:
                current_hunk['lines'].append(line)
                if line.startswith('-'):
                    text = line[1:].rstrip('\r\n')
                    current_hunk['old_block'].append(text)  
                    current_hunk['removed_lines'].append(text)
                elif line.startswith('+'):
                    text = line[1:].rstrip('\r\n')
                    current_hunk['new_lines'].append(text)
                    current_hunk['new_lines_is_addition'].append(True)
                    current_hunk['added_lines'].append(text)  # Store without prefix
                elif line.startswith(' '):
                    text = line[1:].rstrip('\r\n')
                    current_hunk['new_lines'].append(text)
                    current_hunk['new_lines_is_addition'].append(False)
                    current_hunk['old_block'].append(text)
                elif line.startswith('\\'):
                    # Handle "No newline at end of file" marker
                    if "No newline at end of file" in line:
                        current_hunk['missing_newline'] = True
                        logger.debug(f"Found 'No newline at end of file' marker in hunk {current_hunk['number']}")
                # Skip other lines starting with '\'
            
            # Always increment the counter inside the hunk processing
            i += 1
        else:
            # Only increment if we're not in a hunk
            i += 1
    
    # Sort hunks by old_start to ensure they're processed in the correct order
    hunks.sort(key=lambda h: h['old_start'])
    
    # Trim trailing empty lines that are parser artifacts
    # Only trim when:
    # 1. old_count == new_count (no net change in line count)
    # 2. Both have exactly 1 excess line
    # 3. Both end with empty string
    # This indicates a shared context line artifact, not a legitimate diff
    for hunk in hunks:
        old_count = hunk.get('old_count', 0)
        new_count = hunk.get('new_count', 0)
        old_block = hunk.get('old_block', [])
        new_lines = hunk.get('new_lines', [])
        
        old_excess = len(old_block) - old_count
        new_excess = len(new_lines) - new_count
        
        # Only trim if counts are equal AND both have exactly 1 excess AND both end with empty
        if (old_count == new_count and old_excess == 1 and new_excess == 1 and
            old_block and old_block[-1] == '' and new_lines and new_lines[-1] == ''):
            hunk['old_block'] = old_block[:-1]
            hunk['new_lines'] = new_lines[:-1]
    
    # Validate hunk header vs body line counts. A hunk header like
    # "@@ -77,7 +78,7 @@" declares 7 lines on each side; if the body
    # contains significantly fewer lines it indicates an LLM-malformed
    # diff (e.g. a context line emitted where a '-' removal was intended).
    # Flag such hunks so downstream application can reject them with a
    # clear error instead of producing silently-broken output.
    for hunk in hunks:
        declared_old = hunk.get('old_count', 0)
        declared_new = hunk.get('new_count', 0)
        # Re-count from raw body lines (excluding '\' metadata lines)
        body = [ln for ln in hunk.get('lines', []) if not ln.startswith('\\')]
        actual_old = sum(1 for ln in body if ln.startswith(('-', ' ')))
        actual_new = sum(1 for ln in body if ln.startswith(('+', ' ')))
        # Allow a tolerance of 1 for trailing-newline/parser-artifact edge cases.
        old_delta = abs(actual_old - declared_old)
        new_delta = abs(actual_new - declared_new)
        if old_delta > 1 or new_delta > 1:
            # Dedupe: the same diff gets re-parsed by multiple apply strategies
            # (strict → shifted → fuzzy), so log only once per unique hunk.
            # Emitted at debug level: at parse time we don't yet know whether
            # the rescue path below will reconcile counts and the apply will
            # succeed. The pipeline's apply-time checks (pipeline_manager.py)
            # are authoritative for actual failures.
            warn_key = (hunk.get('header', '').strip(), declared_old, declared_new, actual_old, actual_new)
            _seen = getattr(logger, '_malformed_hunk_warned', None)
            if _seen is None:
                _seen = set()
                setattr(logger, '_malformed_hunk_warned', _seen)
            if warn_key not in _seen:
                _seen.add(warn_key)
                logger.debug(
                    f"Malformed hunk #{hunk.get('number')}: header declares "
                    f"-{declared_old},+{declared_new} but body has "
                    f"-{actual_old},+{actual_new} lines. Header: {hunk.get('header', '').strip()}"
                )
            hunk['malformed_header'] = (
                f"hunk header claims {declared_old} old / {declared_new} new lines "
                f"but body contains {actual_old} old / {actual_new} new lines — "
                f"likely a missing '-' removal or extra context line"
            )
            # Two distinct rescue regimes depending on which side is authoritative:
            #
            #   body > header  → model emitted more than it declared (common
            #                    cascading-offset case from e.g. Gemini).  Body
            #                    is truth; overwrite counts so downstream
            #                    truncation / EOF-extension heuristics don't
            #                    misread the region size.
            #
            #   body < header  → truncated diff; model dropped context lines but
            #                    the header honestly describes the target region.
            #                    Keep header counts intact so the existing
            #                    truncation-rescue path (patch_apply.py ~1624)
            #                    can still detect truncation via
            #                    old_count > len(old_block).
            hunk['declared_old_count'] = declared_old
            hunk['declared_new_count'] = declared_new
            if actual_old >= declared_old and actual_new >= declared_new:
                hunk['old_count'] = actual_old
                hunk['new_count'] = actual_new
                hunk['header_corrected'] = True
            else:
                hunk['header_corrected'] = False

    # Check if the diff has a "No newline at end of file" marker
    has_no_newline_marker = "No newline at end of file" in diff_content
    
    # If the diff has a "No newline at end of file" marker and we have hunks, ensure the last hunk has the flag set
    if has_no_newline_marker and hunks and not hunks[-1].get('missing_newline'):
        logger.debug(f"Setting missing_newline flag on last hunk due to marker in diff")
        hunks[-1]['missing_newline'] = True
    
    return hunks
