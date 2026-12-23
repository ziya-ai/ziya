"""
Utilities for applying git diffs.
"""

import os
import subprocess
import tempfile
import glob
import json
import re
import io
from typing import Dict, List, Any, Optional

from app.utils.logging_utils import logger
from ..validation.validators import is_hunk_already_applied, detect_malformed_state
from ..application.patch_apply import apply_diff_with_difflib
from ..core.exceptions import PatchApplicationError
from ..parsing.diff_parser import extract_target_file_from_diff, split_combined_diff, restore_leading_slash
from ..validation.validators import is_new_file_creation
from ..parsing.diff_parser import parse_unified_diff_exact_plus
from ..file_ops.file_handlers import create_new_file, cleanup_patch_artifacts, remove_reject_file_if_exists, detect_line_ending
# Remove circular import
# from .patch_apply import apply_diff_with_difflib


def _diff_has_indentation_changes(git_diff: str) -> bool:
    """
    Check if a diff contains indentation-only changes.
    
    Args:
        git_diff: The git diff content
        
    Returns:
        True if the diff contains indentation-only changes
    """
    lines = git_diff.splitlines()
    removed_lines = []
    added_lines = []
    
    for line in lines:
        if line.startswith('-') and not line.startswith('---'):
            removed_lines.append(line[1:])
        elif line.startswith('+') and not line.startswith('+++'):
            added_lines.append(line[1:])
    
    # Check if any pair of removed/added lines differ only in leading whitespace
    if len(removed_lines) > 0 and len(added_lines) > 0:
        for removed in removed_lines:
            for added in added_lines:
                # Same content when stripped, but different leading whitespace
                if removed.strip() == added.strip() and removed != added:
                    # Check if they differ in leading whitespace
                    if len(removed) - len(removed.lstrip()) != len(added) - len(added.lstrip()):
                        return True
    
    return False


def debug_patch_issues(patch_content: str) -> None:
    """
    Debug common issues in patch files that might cause git apply to fail.
    
    Args:
        patch_content: The patch content to debug
    """
    lines = patch_content.splitlines()
    issues = []
    
    # Check for basic structure
    if not any(line.startswith('diff --git') for line in lines):
        issues.append("Missing 'diff --git' header")
    
    if not any(line.startswith('--- ') for line in lines):
        issues.append("Missing '--- ' header")
        
    if not any(line.startswith('+++ ') for line in lines):
        issues.append("Missing '+++ ' header")
    
    if not any(line.startswith('@@ ') for line in lines):
        issues.append("Missing '@@ ' hunk header")
    
    # Check for line ending consistency
    crlf_count = patch_content.count('\r\n')
    lf_count = patch_content.count('\n') - crlf_count
    if crlf_count > 0 and lf_count > 0:
        issues.append(f"Mixed line endings: {crlf_count} CRLF, {lf_count} LF")
    
    # Check for malformed hunk headers
    for i, line in enumerate(lines):
        if line.startswith('@@ '):
            if not re.match(r'^@@ -\d+(?:,\d+)? \+\d+(?:,\d+)? @@', line):
                issues.append(f"Malformed hunk header at line {i+1}: {line}")
    
    # Check for lines in hunks without proper prefix
    in_hunk = False
    for i, line in enumerate(lines):
        if line.startswith('@@ '):
            in_hunk = True
            continue
        
        if in_hunk and line and not line.startswith((' ', '+', '-', '\\')):
            if line.startswith('diff ') or line.startswith('index ') or line.startswith('--- ') or line.startswith('+++ '):
                in_hunk = False
            else:
                issues.append(f"Line in hunk without proper prefix at line {i+1}: {line}")
    
    # Log all issues
    if issues:
        logger.warning(f"Found {len(issues)} issues in patch:")
        for issue in issues:
            logger.warning(f"  - {issue}")
    else:
        logger.info("No obvious issues found in patch format")
 
def sanitize_patch_for_git_apply(patch_content: str) -> str:
    """
    Sanitize a patch to make it compatible with git apply.
    
    Args:
        patch_content: The original patch content
        
    Returns:
        Sanitized patch content
    """
    # Normalize line endings to LF
    patch_content = patch_content.replace('\r\n', '\n')
    
    lines = patch_content.splitlines()
    sanitized_lines = []
    in_hunk = False
    
    for line in lines:
        # Fix patch headers (no spaces allowed at start of these lines)
        if line.startswith('diff --git') or line.startswith('index ') or \
           line.startswith('--- ') or line.startswith('+++ ') or \
           line.startswith('@@ '):
            in_hunk = line.startswith('@@ ')
            # Ensure no trailing whitespace in headers
            sanitized_lines.append(line.rstrip())
            continue
            
        # Handle hunk content
        if in_hunk:
            # Ensure lines start with proper prefix: ' ', '+', '-', or '\'
            if not line.startswith((' ', '+', '-', '\\')):
                # If we're in a hunk and the line doesn't start with a valid prefix,
                # this is likely the start of a new section
                in_hunk = False
            else:
                sanitized_lines.append(line)
                continue
        
        # Non-hunk lines
        sanitized_lines.append(line)
    
    sanitized_lines = _repair_undercounted_hunk_headers(sanitized_lines)

    # Ensure the patch ends with a newline
    sanitized = '\n'.join(sanitized_lines)
    if not sanitized.endswith('\n'):
        sanitized += '\n'
        
    return sanitized


_HUNK_HDR_RE = re.compile(r'^@@ -(\d+)(?:,(\d+))? \+(\d+)(?:,(\d+))? @@(.*)$')


def _repair_undercounted_hunk_headers(lines: List[str]) -> List[str]:
    """
    Rewrite any @@ header whose declared old/new counts are SMALLER than the
    lines its body actually contains.

    git apply parses exactly the declared number of lines for a hunk and then
    treats whatever follows -- up to the next header -- as trailing garbage,
    exiting 0. An undercounted header therefore applies the first part of the
    hunk and silently drops the rest while the pipeline reports success
    (kimi-k3 half-apply, 2026-09-23: a "-N,6 +N,9" header over a 13/16-line
    replacement hunk landed only the leading comment; see
    tests/diff_test_cases/undercounted_hunk_header_*). Models undercount when
    they stop tallying after the first change block.

    This is a pure recount and deliberately one-directional. OVERcounted
    headers (truncated hunks) are left alone: git rejects those loudly and the
    difflib stage already handles them; recounting them changes matching
    behaviour the regression suite depends on. Blank context lines emitted
    without their leading space ('') are counted as context, as git accepts
    them.
    """
    out: List[str] = []
    i = 0
    n = len(lines)
    while i < n:
        m = _HUNK_HDR_RE.match(lines[i])
        if not m:
            out.append(lines[i])
            i += 1
            continue
        header_idx = len(out)
        out.append(lines[i])
        i += 1
        ctx = rem = add = 0
        while i < n:
            ln = lines[i]
            if _HUNK_HDR_RE.match(ln) or ln.startswith(('diff --git', 'index ', '--- ', '+++ ')):
                break
            if ln.startswith('\\'):
                pass
            elif ln.startswith('-'):
                rem += 1
            elif ln.startswith('+'):
                add += 1
            elif ln.startswith(' ') or ln == '':
                ctx += 1
            else:
                break  # not a hunk line: hunk ended
            out.append(ln)
            i += 1
        body_old, body_new = ctx + rem, ctx + add
        decl_old = int(m.group(2)) if m.group(2) is not None else 1
        decl_new = int(m.group(4)) if m.group(4) is not None else 1
        if body_old > decl_old or body_new > decl_new:
            new_old = max(decl_old, body_old)
            new_new = max(decl_new, body_new)
            logger.warning(
                "Hunk header undercounts its body (declared -%d/+%d, body -%d/+%d); "
                "rewriting to -%d/+%d so git apply does not truncate the hunk",
                decl_old, decl_new, body_old, body_new, new_old, new_new,
            )
            out[header_idx] = (
                f"@@ -{m.group(1)},{new_old} +{m.group(3)},{new_new} @@{m.group(5)}"
            )
    return out

def normalize_patch_with_whatthepatch(patch_content: str) -> str:
    """
    Normalize a patch using whatthepatch to ensure it's valid for git apply.
    
    Args:
        patch_content: The original patch content
        
    Returns:
        Normalized patch content
    """
    try:
        import whatthepatch
        
        # First try to parse the patch
        try:
            patches = list(whatthepatch.parse_patch(patch_content))
        except ValueError as e:
            logger.warning(f"whatthepatch parsing error: {str(e)}")
            # If parsing fails, try to handle embedded diff markers. This path
            # skips sanitize_patch_for_git_apply, so apply the undercount
            # repair here too -- git's silent truncation does not care which
            # normaliser produced the text.
            handled = handle_embedded_diff_markers(patch_content)
            return '\n'.join(_repair_undercounted_hunk_headers(handled.splitlines())) + (
                '\n' if handled.endswith('\n') else ''
            )
                
        if not patches:
            logger.warning("No valid patches found in diff")
            return patch_content
        
        # Fall back to custom sanitization which is more reliable
        return sanitize_patch_for_git_apply(patch_content)
        
    except Exception as e:
        logger.error(f"Error normalizing diff: {str(e)}")
        # Fall back to custom sanitization
        return sanitize_patch_for_git_apply(patch_content)
 
def handle_embedded_diff_markers(diff_content: str) -> str:
    """
    Handle diffs that contain embedded diff markers (lines starting with '---' or '+++')
    that could confuse the parser.
    
    Args:
        diff_content: The diff content to process
        
    Returns:
        The processed diff content
    """
    lines = diff_content.splitlines()
    result = []
    
    # Track if we're in a hunk
    in_hunk = False
    in_header = True
    
    for i, line in enumerate(lines):
        # Always keep diff headers
        if line.startswith(('diff --git', 'index')):
            result.append(line)
            in_header = True
            in_hunk = False
            continue
            
        # File path headers
        if line.startswith(('--- ', '+++ ')):
            result.append(line)
            in_header = True
            in_hunk = False
            continue
            
        # Hunk headers
        if line.startswith('@@'):
            result.append(line)
            in_header = False
            in_hunk = True
            continue
            
        # Handle content lines
        if in_hunk:
            # Only include lines that start with proper diff markers
            if line.startswith((' ', '+', '-')):
                result.append(line)
            elif line.startswith('\\'):  # No newline marker
                result.append(line)
            else:
                # We've reached the end of the hunk
                in_hunk = False
                # If this is a new header, process it in the next iteration
                if line.startswith(('diff --git', '--- ', '+++ ', '@@')):
                    i -= 1  # Back up to reprocess this line
                    continue
        elif not in_header:
            # We're outside a hunk and not in a header
            if line.startswith(('diff --git', '--- ', '+++ ', '@@')):
                i -= 1  # Back up to reprocess this line as a header
                continue
    
    return '\n'.join(result)

def clean_input_diff(diff_content: str) -> str:
    """
    Initial cleanup of diff content before parsing, with strict hunk enforcement.
    
    Args:
        diff_content: The diff content to clean
        
    Returns:
        The cleaned diff content
    """
    logger.debug(diff_content)

    result_lines = []

    # Split into lines for processing
    lines = diff_content.splitlines()

    # Track the current file and hunk state
    current_file = None
    in_hunk = False
    skip_until_next_file = False

    # For the strict hunk approach
    old_count = 0
    new_count = 0
    minus_seen = 0
    plus_seen = 0

    def reset_hunk_state():
        nonlocal in_hunk, old_count, new_count, minus_seen, plus_seen
        in_hunk = False
        old_count = 0
        new_count = 0
        minus_seen = 0
        plus_seen = 0

    for line in lines:
        # Reset skip flag on new file header
        if line.startswith('diff --git'):
            skip_until_next_file = False
            current_file = None
            reset_hunk_state()
            result_lines.append(line)
            continue

        # Track file paths
        if line.startswith('--- '):
            parts = line.split(' ', 1)
            if len(parts) > 1:
                current_file = parts[1]
            else:
                current_file = None
            result_lines.append(line)
            continue

        if line.startswith('+++ '):
            result_lines.append(line)
            continue

        # Hunk header
        if line.startswith('@@'):
            # Close out any prior hunk
            reset_hunk_state()
            in_hunk = True
            skip_until_next_file = False

            result_lines.append(line)  # Keep the hunk header

            # Parse the line to find old_count/new_count
            match = re.match(r'^@@ -\d+(?:,(\d+))? \+\d+(?:,(\d+))? @@', line)
            if match:
                old_count = int(match.group(1)) if match.group(1) else 1
                new_count = int(match.group(2)) if match.group(2) else 1
            continue

        if skip_until_next_file:
            # We skip lines until next file/hunk
            continue

        # If we're inside a hunk, keep all diff lines.  Header counts are
        # often wrong; correct_git_diff will recalculate them downstream.
        if in_hunk:
            if line.startswith('-'):
                result_lines.append(line)
                continue

            if line.startswith('+'):
                result_lines.append(line)
                continue

            if line.startswith(' '):
                # context lines are always okay
                result_lines.append(line)
                continue

            # If we get here and it's not -, +, or space => presumably hunk is done
            reset_hunk_state()
            result_lines.append(line)
            continue

        # If not in a hunk, just pass the line along
        result_lines.append(line)

    # End of loop
    result = '\n'.join(result_lines)
    # Preserve trailing newline if original had one
    if diff_content.endswith('\n'):
        result += '\n'
    return result

def correct_git_diff(git_diff: str, file_path: str) -> str:
    """
    Correct a git diff using unidiff for parsing and validation.
    Handles embedded diff markers and other edge cases.
    
    Args:
        git_diff: The git diff content to correct
        file_path: The target file path
        
    Returns:
        The corrected git diff
    """
    logger.info(f"Processing diff for {file_path}")

    try:
        # Clean up the diff content first
        cleaned_diff = clean_input_diff(git_diff)

        # Extract headers from original diff
        diff_lines = git_diff.splitlines()
        headers = []
        for line in diff_lines:
            if line.startswith(('diff --git', 'index', '--- ', '+++ ')):
                headers.append(line)
            elif line.startswith('@@'):
                break

        # Modify hunk headers to be more lenient about line counts
        lines = cleaned_diff.splitlines()

        try:
            # Parse and normalize with whatthepatch
            logger.info(f"Normalizing diff with whatthepatch")
            try:
                import whatthepatch
                parsed_patches = list(whatthepatch.parse_patch(cleaned_diff))
            except ValueError as e:
                logger.warning(f"whatthepatch parsing error: {str(e)}")
                # If parsing fails, return the diff as-is and let
                # downstream stages handle it.
                return cleaned_diff
                
            if not parsed_patches:
                logger.warning("No valid patches found in diff")
                return cleaned_diff
            
            # Reconstruct normalized diff
            result = headers # start with original headers

            # Extract original hunks
            original_hunks = []
            current_hunk = []
            for line in cleaned_diff.splitlines():
                if line.startswith('@@'):
                    if current_hunk:
                        original_hunks.append(current_hunk)
                    current_hunk = [line]
                elif current_hunk:
                    # Include all lines after hunk header until next hunk or end
                    if line.startswith(('+', '-', ' ', '')):
                        current_hunk.append(line)
                    elif line.startswith('diff '):
                        # New file, stop current hunk
                        break
            if current_hunk:
                original_hunks.append(current_hunk)
                
            # Process each hunk while preserving structure
            for hunk in original_hunks:
                hunk_header = hunk[0]
                match = re.match(r'^@@ -(\d+)(?:,(\d+))? \+(\d+)(?:,(\d+))? @@', hunk_header)
                if not match:
                    continue
                old_start = int(match.group(1))
                new_start = int(match.group(3))
                # Preserve original header counts for truncated diffs
                header_old_count = int(match.group(2)) if match.group(2) else 1
                header_new_count = int(match.group(4)) if match.group(4) else 1
                # Count actual changes in this hunk
                old_count = sum(1 for line in hunk[1:] if line.startswith((' ', '-')))
                new_count = sum(1 for line in hunk[1:] if line.startswith((' ', '+')))
                # Use the larger of header vs actual to handle truncated diffs
                old_count = max(old_count, header_old_count)
                new_count = max(new_count, header_new_count)
                result.append(f"@@ -{old_start},{old_count} +{new_start},{new_count} @@")
                result.extend(hunk[1:])
            normalized_diff = '\n'.join(result) + '\n'
            logger.info(f"Successfully normalized diff")
            return normalized_diff

        except Exception as e:
            logger.error(f"Error normalizing diff: {str(e)}")
            raise

    except Exception as e:
        logger.error(f"Error correcting diff: {str(e)}")
        raise

def create_diff_from_hunk(hunk: Dict[str, Any], file_path: str) -> str:
    """
    Create a unified diff from a single hunk.
    
    Args:
        hunk: The hunk to convert to a diff
        file_path: Path to the file
        
    Returns:
        A unified diff containing just this hunk
    """
    # Create a minimal diff header
    diff_lines = []
    diff_lines.append(f"diff --git a/{file_path} b/{file_path}")
    diff_lines.append(f"--- a/{file_path}")
    diff_lines.append(f"+++ b/{file_path}")
    
    # Create the hunk header
    header = f"@@ -{hunk['old_start']},{hunk['old_lines']} +{hunk['new_start']},{hunk['new_lines']} @@"
    diff_lines.append(header)
    
    # Add the hunk content
    for line in hunk['old_block']:
        diff_lines.append(f"-{line}")
    for line in hunk['new_lines']:
        diff_lines.append(f"+{line}")
    
    return '\n'.join(diff_lines)

def reduce_hunk_context(hunk: Dict[str, Any], context_lines: int = 1) -> Dict[str, Any]:
    """
    Reduce the context lines in a hunk to make it more likely to apply.
    
    Args:
        hunk: The hunk to modify
        context_lines: Number of context lines to keep (0 for no context)
        
    Returns:
        A new hunk with reduced context
    """
    # Create a copy of the hunk to modify
    reduced_hunk = {
        'old_start': hunk['old_start'],
        'old_lines': hunk['old_lines'],
        'new_start': hunk['new_start'],
        'new_lines': hunk['new_lines'],
        'number': hunk['number'],
        'original_hunk': hunk.get('original_hunk', hunk['number'])
    }
    
    # Extract the changes from the old block
    old_block = hunk['old_block']
    new_lines = hunk['new_lines']
    
    # Identify which lines are context (present in both old and new)
    context_indices = []
    for i, line in enumerate(old_block):
        if line in new_lines:
            context_indices.append(i)
    
    # Keep only the specified number of context lines
    if context_lines == 0:
        # No context, just keep the changed lines
        reduced_old_block = [line for i, line in enumerate(old_block) if i not in context_indices]
        reduced_new_lines = [line for line in new_lines if line not in old_block]
    else:
        # Keep limited context
        reduced_old_block = []
        reduced_new_lines = []
        # TODO: Implement context reduction logic
        # This is more complex and would require tracking which lines are
        # context vs. changes and keeping only N context lines
    
    reduced_hunk['old_block'] = reduced_old_block
    reduced_hunk['new_lines'] = reduced_new_lines
    
    return reduced_hunk

# patch's per-file summary: "1 out of 5 hunks failed--saving rejects to -"
# (BSD) or "1 out of 5 hunks FAILED -- saving rejects to file x.rej" (GNU).
_PATCH_SUMMARY_RE = re.compile(r'^\s*\d+ out of \d+ hunks? (?:failed|FAILED|ignored)\b')


def parse_patch_output(patch_output: str, stderr: str = "") -> Dict[int, Dict[str, Any]]:

    """
     Parse patch command output to determine which hunks succeeded/failed.
    Args:
        patch_output: The output from the patch command
        stderr: The stderr output from the patch command (optional)
        
    Returns:
        A dictionary mapping hunk number to status information
    """
    hunk_status = {}
    logger.debug(f"Parsing patch output:\n{patch_output}")
    if stderr:
        logger.debug(f"Stderr output:\n{stderr}")
        
    # Check if the patch was detected as already applied or reversed
    reversed_or_applied = "Reversed (or previously applied)" in patch_output
        
    # First check for corrupt patch errors in stderr
    if stderr and "corrupt patch" in stderr:
        logger.warning(f"Corrupt patch detected in stderr: {stderr}")
        # Mark all hunks as failed
        for i in range(1, 10):  # Assume up to 10 hunks for safety
            hunk_status[i] = {
               "status": "failed",
               "error": "corrupt_patch",
               "details": f"Corrupt patch detected: {stderr.strip()}"
            }
        return hunk_status

    in_patch_output = False
    current_hunk = None
    
    # Check for malformed patch errors in stderr
    malformed_hunks = set()
    if stderr:
        # Check for general malformed patch errors (without hunk number)
        if "malformed patch" in stderr.lower():
            logger.warning(f"Malformed patch detected in stderr: {stderr}")
            # If no specific hunk number, mark all hunks as failed
            if "Hunk #" not in stderr:
                # Return empty dict to indicate general failure
                # The caller should check return code
                return {}
        
        # Extract hunk numbers from malformed patch errors
        malformed_pattern = re.compile(r'malformed patch at line \d+:.*?Hunk #(\d+)')
        for match in malformed_pattern.finditer(stderr):
            hunk_num = int(match.group(1))
            malformed_hunks.add(hunk_num)
            logger.debug(f"Found malformed patch for Hunk #{hunk_num}")
            hunk_status[hunk_num] = {
                "status": "failed",
                "error": "malformed_patch",
                "details": f"Malformed patch detected in hunk #{hunk_num}"
            }
    
    # Process stdout for success/failure information
    for line in patch_output.splitlines():
        if "Patching file" in line:
            in_patch_output = True
            current_hunk = None
            continue
        if not in_patch_output:
            continue

        # "1 out of 5 hunks failed--saving rejects to -" ends the file's hunk
        # lines.  It names no hunk, so it was read as a second status of the
        # hunk named last: a final hunk that patch had applied was recorded
        # as failed and handed to the later stages to apply again.  With
        # --reject-file=- the rejected hunk bodies follow on stdout; those are
        # file content, not status lines, so nothing is read until the next
        # "Patching file".
        if _PATCH_SUMMARY_RE.match(line):
            in_patch_output = False
            current_hunk = None
            continue

        # Track the current hunk number
        hunk_match = re.search(r'Hunk #(\d+)', line)
        if hunk_match:
            current_hunk = int(hunk_match.group(1))

        # Check for significant adjustments that should invalidate "success"
        if current_hunk is not None:
            # If this hunk was marked as malformed, it's definitely failed for this stage
            if current_hunk in malformed_hunks:
                # Only update if not already set
                if current_hunk not in hunk_status:
                    hunk_status[current_hunk] = {
                        "status": "failed",
                        "error": "malformed_patch",
                        "details": f"Malformed patch detected in hunk #{current_hunk}"
                    }
                logger.debug(f"Hunk {current_hunk} failed due to malformed patch")
                continue
                
            if "succeeded at" in line:
                position_match = re.search(r'succeeded at (\d+)', line)
                position = int(position_match.group(1)) if position_match else None
                
                # Check if there was fuzz applied
                fuzz_match = re.search(r'with fuzz (\d+)', line)
                fuzz = int(fuzz_match.group(1)) if fuzz_match else 0

                # If the patch was detected as reversed or already applied, we need to be more careful
                # Don't automatically mark as already_applied - we need to verify the actual file content
                status = "needs_verification" if reversed_or_applied else "succeeded"
                hunk_status[current_hunk] = {
                    "status": status,
                    "position": position,
                    "fuzz": fuzz,
                    "reversed_or_applied_detected": reversed_or_applied
                }
                logger.debug(f"Hunk {current_hunk} {status} at position {position}" +
                            (f" with fuzz {fuzz}" if fuzz > 0 else ""))
            elif "failed" in line:
                position_match = re.search(r'FAILED at (\d+)', line)
                position = int(position_match.group(1)) if position_match else None
                
                hunk_status[current_hunk] = {
                    "status": "failed",
                    "position": position,
                    "error": "application_failed"
                }
                logger.debug(f"Hunk {current_hunk} failed at position {position}")
            elif "already applied" in line:
                position_match = re.search(r'already applied at position (\d+)', line)
                position = int(position_match.group(1)) if position_match else None
                
                hunk_status[current_hunk] = {
                    "status": "already_applied",
                    "position": position
                }
                logger.debug(f"Hunk {current_hunk} already applied at position {position}")

        # Match lines like "Hunk #1 succeeded at 6."
        match = re.search(r'Hunk #(\d+) (succeeded at \d+(?:\s+with fuzz \d+)?|failed|is already applied)', line)
        if match:
            hunk_num = int(match.group(1))
            result = match.group(2)
            
            # Skip if we've already processed this hunk above
            if hunk_num in hunk_status:
                continue
                
            # Process based on the result
            if 'succeeded' in result:
                position_match = re.search(r'at (\d+)', result)
                position = int(position_match.group(1)) if position_match else None
                
                fuzz_match = re.search(r'with fuzz (\d+)', result)
                fuzz = int(fuzz_match.group(1)) if fuzz_match else 0

                # If the patch was detected as reversed or already applied, we need to be more careful
                # Don't automatically mark as already_applied - we need to verify the actual file content
                status = "needs_verification" if reversed_or_applied else "succeeded"
                hunk_status[hunk_num] = {
                    "status": status,
                    "position": position,
                    "fuzz": fuzz,
                    "reversed_or_applied_detected": reversed_or_applied
                }
                logger.debug(f"Hunk {hunk_num} {status} at position {position}" + 
                            (f" with fuzz {fuzz}" if fuzz > 0 else ""))
            elif 'failed' in result:
                position_match = re.search(r'at (\d+)', result)
                position = int(position_match.group(1)) if position_match else None
                
                hunk_status[hunk_num] = {
                    "status": "failed",
                    "position": position,
                    "error": "application_failed"
                }
                logger.debug(f"Hunk {hunk_num} failed at position {position}")
            elif 'already applied' in result:
                position_match = re.search(r'at position (\d+)', result)
                position = int(position_match.group(1)) if position_match else None
                
                hunk_status[hunk_num] = {
                    "status": "already_applied",
                    "position": position
                }
                logger.debug(f"Hunk {hunk_num} already applied at position {position}")

    logger.debug(f"Final hunk status: {json.dumps(hunk_status, indent=2)}")
    return hunk_status

def apply_diff_atomically(file_path: str, git_diff: str) -> Dict[str, Any]:
    """
    Apply a git diff atomically to avoid race conditions with file watchers.
    
    This function applies all hunks in memory and writes the result in a single operation,
    preventing partial updates that can trigger file watchers prematurely.
    
    Args:
        file_path: Path to the file to modify
        git_diff: The git diff to apply
        
    Returns:
        Dict with status information about the operation
    """
    logger.info(f"Applying diff atomically to {file_path}")

    # CLI entry point; same unterminated-final-line hazard as the pipeline.
    from app.utils.diff_utils.core.text_normalization import terminate_diff_text
    git_diff = terminate_diff_text(git_diff)
    
    # Read the original file content
    try:
        with open(file_path, 'r', encoding='utf-8') as f:
            original_content = f.read()
            original_lines = original_content.splitlines(True)  # Keep line endings
    except FileNotFoundError:
        if is_new_file_creation(git_diff.splitlines()):
            # Handle new file creation
            user_codebase_dir = os.environ.get("ZIYA_USER_CODEBASE_DIR", "")
            create_new_file(git_diff, user_codebase_dir)
            return {"status": "success", "details": {"new_file": True, "changes_written": True}}
        else:
            return {"status": "error", "details": {"error": f"File not found: {file_path}"}}
    
    # Parse the hunks
    try:
        hunks = list(parse_unified_diff_exact_plus(git_diff, file_path))
        if not hunks:
            return None  # Fall through to full pipeline
    except Exception as e:
        logger.error(f"Error parsing diff: {str(e)}")
        return None  # Fall through to full pipeline
    
    # Check for malformed hunks first
    malformed_hunks = []
    for i, hunk in enumerate(hunks, 1):
        hunk_id = hunk.get('number', i)
        
        # Check if the hunk is malformed.  Counts are optional in a unified
        # diff header ("@@ -63 +63 @@"); the parser defaults them to 1.
        if 'header' in hunk and '@@ -' in hunk['header']:
            header_match = re.match(r'^@@ -(\d+)(?:,(\d+))? \+(\d+)(?:,(\d+))? @@', hunk['header'])
            if not header_match:
                logger.warning(f"Malformed hunk header detected: {hunk['header']}")
                malformed_hunks.append(hunk_id)
                continue
        
        # Check if essential hunk data is missing
        if 'old_block' not in hunk or 'new_lines' not in hunk:
            logger.warning(f"Malformed hunk detected: missing old_block or new_lines")
            malformed_hunks.append(hunk_id)
            continue
    
    # If any hunks are malformed, return an error
    if malformed_hunks:
        logger.warning(f"Found {len(malformed_hunks)} malformed hunks in atomic path, falling back to pipeline")
        return None  # Pipeline handles malformed hunks with line number correction
    
    # Check if all hunks are already applied
    all_already_applied = True
    already_applied_hunks = []
    from ..validation.validators import normalize_line_for_comparison
    # Normalize the file ONCE and thread it through every probe. Without
    # this, each position probe re-normalized the entire file inside
    # _check_pure_addition_already_applied, making the scan O(N^2) in file
    # size — ~50s on a 275KB changelog for a fresh add-only diff. And the
    # worst case is the NORMAL case: a fresh (not-yet-applied) hunk never
    # matches, so the loop never breaks early.
    _file_normalized = [normalize_line_for_comparison(l) for l in original_lines]
    _file_norm_joined = "\n".join(_file_normalized)

    for i, hunk in enumerate(hunks, 1):
        hunk_applied = False
        _malformed = detect_malformed_state(original_lines, hunk)

        # Fast negative for pure additions: if the normalized added block
        # does not occur anywhere in the file, no position can report
        # "already applied" — skip the full position scan. (Presence of the
        # block as consecutive lines implies substring presence in the
        # joined normalized text, so substring absence proves absence; a
        # substring false-positive merely falls through to the full scan.)
        hunk_lines = hunk.get('lines', [])
        _removed = [l for l in hunk_lines if l.startswith('-') and not l.startswith('---')]
        _added = [l[1:] for l in hunk_lines if l.startswith('+') and not l.startswith('+++')]
        if not _removed and _added:
            _added_norm = [normalize_line_for_comparison(l) for l in _added]
            while _added_norm and _added_norm[-1] == '':
                _added_norm.pop()
            if _added_norm and "\n".join(_added_norm) not in _file_norm_joined:
                all_already_applied = False
                break

        for pos in range(len(original_lines) + 1):  # +1 to allow checking at EOF
            if is_hunk_already_applied(original_lines, hunk, pos, ignore_whitespace=True,
                                       _malformed=_malformed, _file_normalized=_file_normalized):
                already_applied_hunks.append(i)
                hunk_applied = True
                break
        if not hunk_applied:
            all_already_applied = False
            break
    
    if all_already_applied:
        logger.info("All hunks are already applied")
        return {"status": "success", "details": {"already_applied": already_applied_hunks, "changes_written": False}}
    
    # Apply the diff in memory using difflib
    try:
        from io import StringIO
        from .patch_apply import apply_diff_with_difflib_hybrid_forced
        
        # Apply the diff to the content
        modified_lines = apply_diff_with_difflib_hybrid_forced(file_path, git_diff, original_lines)
        modified_content = ''.join(modified_lines)
        
        # Check if content actually changed
        if modified_content == original_content:
            logger.warning("Atomic application made no changes, falling back to full pipeline")
            return None  # Pipeline has line number correction and fuzzy matching
        
        # Verify changes with language handler
        try:
            from ..language_handlers import LanguageHandlerRegistry
            handler_class = LanguageHandlerRegistry.get_handler(file_path)
            is_valid, error_msg = handler_class.verify_changes(original_content, modified_content, file_path)
            if not is_valid:
                logger.error(f"Language validation failed: {error_msg}")
                return {"status": "error", "details": {"type": "language_validation", "message": error_msg}}
            has_duplicates, duplicates = handler_class.detect_duplicates(original_content, modified_content)
            if has_duplicates:
                logger.warning(f"Duplicate code detected in {file_path}: {', '.join(duplicates)}")
                # Advisory only — false positives from keyword matching (e.g. 'if' blocks)
                # are common in large TSX files.  Don't block diff application.
        except ImportError:
            logger.debug("Language handlers not available for validation")
        except Exception as e:
            logger.warning(f"Error in language validation: {str(e)}")
        
        # Atomic write: write to a temp file in the same directory, fsync,
        # then replace.  os.replace() is atomic on POSIX; on Windows it is
        # the best available primitive (overwrites target if it exists).
        target_dir = os.path.dirname(file_path) or '.'
        # Keep the file's own line ending instead of os.linesep
        newline = detect_line_ending(file_path)
        fd = None
        tmp_path = None
        try:
            fd, tmp_path = tempfile.mkstemp(dir=target_dir, suffix='.tmp')
            with os.fdopen(fd, 'w', encoding='utf-8', newline=newline) as tmp_f:
                fd = None  # os.fdopen takes ownership of the fd
                tmp_f.write(modified_content.replace('\r\n', '\n'))
                tmp_f.flush()
                os.fsync(tmp_f.fileno())
            # Preserve original file permissions
            os.chmod(tmp_path, os.stat(file_path).st_mode)
            os.replace(tmp_path, file_path)
            tmp_path = None  # rename succeeded, nothing to clean up
        finally:
            if fd is not None:
                os.close(fd)
            if tmp_path is not None and os.path.exists(tmp_path):
                os.unlink(tmp_path)
        
        logger.info(f"Successfully wrote changes to {file_path}")
        return {"status": "success", "details": {"succeeded": list(range(1, len(hunks) + 1)), "changes_written": True}}

    except PatchApplicationError as e:
        # Preserve the structured diagnostic from patch_apply instead of
        # falling through to the full pipeline with an opaque None.  The CLI
        # renderer relies on 'failures[*].details.diagnostic' to show the
        # user (and any LLM reading stderr) why the hunk didn't match.
        logger.error(f"Error applying diff: {str(e)}")
        details = dict(e.details) if isinstance(e.details, dict) else {}
        details.setdefault("message", str(e))
        return details
        
    except Exception as e:
        logger.error(f"Error applying diff: {str(e)}")
        logger.info("Falling back to full pipeline after atomic application error")
        return None  # Fall through to full pipeline
    finally:
        # Clean up any temporary files
        cleanup_patch_artifacts(os.path.dirname(file_path), file_path)

def extract_remaining_hunks(git_diff: str, hunk_status: Dict[int, bool]) -> str:
    """
    Extract hunks that weren't successfully applied.
    
    Args:
        git_diff: The git diff content
        hunk_status: Dictionary mapping hunk number to success status
        
    Returns:
        A diff containing only the hunks that failed to apply
    """
    logger.debug("Extracting remaining hunks from diff")

    logger.debug(f"Hunk status before extraction: {json.dumps({str(k): v for k, v in hunk_status.items()}, indent=2)}")

    # Parse the original diff into hunks
    lines = git_diff.splitlines()
    hunks = []
    current_hunk = []
    file_headers = []
    current_file_headers = []
    hunk_count = 0
    in_hunk = False
    in_file = False
    current_file = None

    # Group hunks by file
    file_to_hunks = {}

    for line in lines:
        # Track file boundaries
        if line.startswith('diff --git'):
            # Save previous file headers and hunks
            if current_file and current_file_headers:
                file_to_hunks[current_file] = {
                    'headers': current_file_headers.copy(),
                    'hunks': []
                }
                
            # Start new file
            in_file = True
            current_file = line
            current_file_headers = [line]
            continue
        
        # Collect file headers
        if line.startswith(('--- ', '+++ ', 'index ')):
            if in_file:
                current_file_headers.append(line)
                if line.startswith('+++ '):
                    # Extract file path as key
                    current_file = line
            continue
            
        # Process hunk headers
        if line.startswith('@@'):
            hunk_count += 1
            if current_hunk:
                if current_file in file_to_hunks:
                    file_to_hunks[current_file]['hunks'].append((hunk_count - 1, current_hunk))
                else:
                    file_to_hunks[current_file] = {
                        'headers': current_file_headers.copy(),
                        'hunks': [(hunk_count - 1, current_hunk)]
                    }

            # Only start collecting if this hunk failed
            if hunk_count in hunk_status and not hunk_status[hunk_count]:
                logger.debug(f"Including failed hunk #{hunk_count}")
                current_hunk = [line] # Keep original header
                in_hunk = True
            else:
                logger.debug(f"Skipping successful hunk #{hunk_count}")
                current_hunk = []
                in_hunk = False
            continue
            
        # Collect hunk content
        if in_hunk:
            current_hunk.append(line)
            # Check for end of hunk (non-context, non-diff line)
            if not line.startswith((' ', '+', '-', '\\')):
                # End of hunk reached
                if current_hunk and current_file:
                    if current_file in file_to_hunks:
                        file_to_hunks[current_file]['hunks'].append((hunk_count, current_hunk))
                    else:
                        file_to_hunks[current_file] = {
                            'headers': current_file_headers.copy(),
                            'hunks': [(hunk_count, current_hunk)]
                        }
                current_hunk = []
                in_hunk = False

    # Add the last hunk if we have one
    if current_hunk and current_file:
        if current_file in file_to_hunks:
            file_to_hunks[current_file]['hunks'].append((hunk_count, current_hunk))
        else:
            file_to_hunks[current_file] = {
                'headers': current_file_headers.copy(),
                'hunks': [(hunk_count, current_hunk)]
            }

    # Build final result with proper file structure
    result = []
    
    # Now build the result with proper file structure
    for file_key, file_data in file_to_hunks.items():
        # Only include files that have at least one failed hunk
        if not file_data['hunks']:
            continue
            
        # Add file headers
        result.extend(file_data['headers'])
        
        # Add all hunks for this file
        for hunk_id, hunk_lines in file_data['hunks']:
            # Skip empty hunks
            if not hunk_lines:
                continue
            result.extend(hunk_lines)

    if not result:
        logger.warning("No hunks to extract")
        return ''

    final_diff = '\n'.join(result)
    if not final_diff.endswith('\n'):
        final_diff += '\n'
    logger.debug(f"Extracted diff for remaining hunks:\n{final_diff}")
    return final_diff

def _repair_idempotent_additions(git_diff: str, file_path: str) -> str:
    """
    Repair hunks whose reconstructed old-block is offset because the diff marks
    a line as an addition ('+') that ALREADY EXISTS in the target file (an
    "idempotent addition").

    Such a defect shifts the hunk's old-side by one line. When the hunk is also
    structurally similar to a neighbour (identical adjacent blocks), the applier
    can anchor both at colliding positions and silently scramble the output.

    The repair is deliberately conservative and language-agnostic:
      * Gate  - only touch a hunk whose old-block does NOT already match the
                file exactly (working hunks are never modified).
      * Promote a single already-present, non-blank '+' line to context and
                keep it ONLY if that yields a UNIQUE exact match in the file.
      * Never promote whitespace-only/blank added lines (they match everywhere
                and carry no anchoring identity).
      * If promotion yields zero or multiple matches, leave the hunk untouched
                and let the normal matching / collision-guard paths handle it.

    Returns the (possibly rewritten) diff text; returns the input unchanged if
    nothing qualifies or parsing fails.
    """
    try:
        file_lines = []
        try:
            with open(file_path, 'r', encoding='utf-8', errors='ignore') as f:
                file_lines = f.read().splitlines()
        except (FileNotFoundError, OSError):
            return git_diff
        if not file_lines:
            return git_diff

        def _norm(s: str) -> str:
            return s.rstrip().replace('\t', '    ')

        def _find_exact(block):
            if not block:
                return []
            nb = [_norm(x) for x in block]
            hits = []
            for i in range(len(file_lines) - len(block) + 1):
                if [_norm(x) for x in file_lines[i:i + len(block)]] == nb:
                    hits.append(i)
            return hits

        body = git_diff.splitlines()
        i = 0
        out = []
        while i < len(body) and not body[i].startswith('@@'):
            out.append(body[i])
            i += 1
        if i >= len(body):
            return git_diff  # no hunks

        starts = [j for j in range(i, len(body)) if body[j].startswith('@@')]
        starts.append(len(body))
        changed = False
        for hi in range(len(starts) - 1):
            header = body[starts[hi]]
            raw = body[starts[hi] + 1:starts[hi + 1]]
            # classify: (type, content) for each raw body line
            seq = []
            for r in raw:
                if r.startswith('+'):
                    seq.append(('added', r[1:]))
                elif r.startswith('-'):
                    seq.append(('removed', r[1:]))
                else:
                    seq.append(('context', r[1:] if r.startswith(' ') else r))
            old_block = [c for (t, c) in seq if t in ('context', 'removed')]
            # Gate: skip hunks that already match the file exactly.
            if _find_exact(old_block):
                out.append(header)
                out.extend(raw)
                continue
            # Try promoting each non-blank added line, one at a time.
            promote_idx = None
            for k, (t, c) in enumerate(seq):
                if t != 'added' or c.strip() == '':
                    continue
                cand = [c2 for j2, (t2, c2) in enumerate(seq)
                        if t2 in ('context', 'removed') or j2 == k]
                if len(_find_exact(cand)) == 1:
                    promote_idx = k
                    break
            if promote_idx is None:
                out.append(header)
                out.extend(raw)
                continue
            # Rewrite the promoted '+' line to context and recompute counts.
            new_body = []
            for k, r in enumerate(raw):
                new_body.append((' ' + r[1:]) if k == promote_idx else r)
            old_c = sum(1 for r in new_body if r.startswith(' ') or r.startswith('-'))
            new_c = sum(1 for r in new_body if r.startswith(' ') or r.startswith('+'))
            m = re.match(r'@@ -(\d+)(?:,\d+)? \+(\d+)(?:,\d+)? @@(.*)', header)
            if not m:
                out.append(header)
                out.extend(raw)
                continue
            new_header = f"@@ -{m.group(1)},{old_c} +{m.group(2)},{new_c} @@{m.group(3)}"
            logger.info(f"Idempotent-addition repair: promoted already-present line "
                        f"'{seq[promote_idx][1].strip()}' to context in hunk at {header.strip()}")
            out.append(new_header)
            out.extend(new_body)
            changed = True

        if not changed:
            return git_diff
        repaired = "\n".join(out)
        if git_diff.endswith('\n') and not repaired.endswith('\n'):
            repaired += '\n'
        return repaired
    except Exception as e:
        logger.debug(f"Idempotent-addition repair skipped due to error: {e}")
        return git_diff

def use_git_to_apply_code_diff(git_diff: str, file_path: str) -> None:
    """
    Apply a git diff to the user's codebase.
    Main entry point for patch application.

    If ZIYA_FORCE_DIFFLIB environment variable is set, bypasses system patch
    and uses difflib directly.

    Args:
        git_diff (str): The git diff to apply
        file_path (str): Path to the target file
    """
    logger.info("Starting diff application process...")
    logger.debug("Original diff content:")
    logger.debug(git_diff)
    
    # Split combined diffs if present
    individual_diffs = split_combined_diff(git_diff)
    if len(individual_diffs) > 1:
        # Find the diff that matches our target file
        matching_diff = next((diff for diff in individual_diffs 
                            if extract_target_file_from_diff(diff) == file_path), None)
        if matching_diff:
            git_diff = matching_diff
    
    changes_written = False
    results = {
        "succeeded": [],
        "failed": [],
        "already_applied": [],
        "hunk_statuses": {}
    }
    
    # Correct the diff using existing functionality
    if file_path:
        git_diff = correct_git_diff(git_diff, file_path)
    else:
        file_path = extract_target_file_from_diff(git_diff)
        if not file_path:
            raise ValueError("Could not determine target file path")
    
    # Use atomic application to avoid race conditions with file watchers
    atomic_result = apply_diff_atomically(file_path, git_diff)
    if atomic_result:
        return atomic_result

    user_codebase_dir = os.environ.get("ZIYA_USER_CODEBASE_DIR")
    if not user_codebase_dir:
        raise ValueError("ZIYA_USER_CODEBASE_DIR environment variable is not set")

    logger.info(f"git_diff before splitlines: length={len(git_diff)}, bytes={git_diff.encode('utf-8')[:50]}")
    # Split into lines for analysis
    diff_lines = git_diff.splitlines()
    logger.info(f"git_diff after splitlines: length={len(git_diff)}, bytes={git_diff.encode('utf-8')[:50]}")
    logger.info(f"diff_lines length: {len(diff_lines)}")

    # Extract target file path first
    file_path = None
    for line in diff_lines:
        if line.startswith('diff --git'):
            _, _, path = line.partition(' b/')
            # Restore an absolute target's leading slash before resolving;
            # os.path.join leaves an absolute path unchanged.
            restored = restore_leading_slash(path)
            file_path = restored if restored.startswith('/') else os.path.join(user_codebase_dir, restored)
            break

    # Handle new file creation
    if is_new_file_creation(diff_lines):
        create_new_file(git_diff, user_codebase_dir)
        cleanup_patch_artifacts(user_codebase_dir, file_path)
        return
        
    # If force difflib flag is set, skip system patch entirely
    if os.environ.get('ZIYA_FORCE_DIFFLIB'):
        logger.info("Force difflib mode enabled, bypassing system patch")
        try:
            apply_diff_with_difflib(file_path, git_diff)
            return
        except Exception as e:
            raise PatchApplicationError(str(e), {"status": "error", "type": "difflib_error"})

    results = {"succeeded": [], "already_applied": [], "failed": []}

    # Read original content before any modifications
    try:
        with open(file_path, 'r', encoding='utf-8') as f:
            original_content = f.read()
    except FileNotFoundError:
        original_content = ""

    try:
        # Check if file exists before attempting patch
        if not os.path.exists(file_path) and not is_new_file_creation(diff_lines):
            raise PatchApplicationError(f"Target file does not exist: {file_path}", {
                "status": "error",
                "type": "missing_file",
                "file": file_path
            })
        
        # Check if diff contains indentation-only changes
        has_indentation_changes = _diff_has_indentation_changes(git_diff)
        if has_indentation_changes:
            logger.info("Detected indentation changes in diff - will apply WITHOUT --ignore-whitespace")
        
        logger.info("Starting patch application pipeline...")
        logger.debug("About to run patch command with:")
        logger.debug(f"CWD: {user_codebase_dir}")
        logger.debug(f"Input length: {len(git_diff)} bytes")
        changes_written = False
        
        # Build dry-run patch command - exclude --ignore-whitespace for indentation changes
        dry_run_cmd = ['patch', '-p1', '--forward', '--no-backup-if-mismatch', '--reject-file=-', '--batch']
        if not has_indentation_changes:
            dry_run_cmd.append('--ignore-whitespace')
        dry_run_cmd.extend(['--verbose', '--dry-run', '-i', '-'])
        
        # Do a dry run to see what we're up against on first pass
        patch_result = subprocess.run(
            dry_run_cmd,
            input=git_diff,
            encoding='utf-8',
            cwd=user_codebase_dir,
            capture_output=True,
            text=True,
            timeout=10
        )
        logger.debug(f"stdout: {patch_result.stdout}")
        logger.debug(f"stderr: {patch_result.stderr}")
        logger.debug(f"Return code: {patch_result.returncode}")

        hunk_status = {}
        patch_output = ""
        file_was_modified = False
        has_line_mismatch = False
        has_large_offset = False
        has_fuzz = False
        patch_reports_success = False

        # Parse the dry run output
        dry_run_status = parse_patch_output(patch_result.stdout)
        hunk_status = dry_run_status
        already_applied = (not "No file to patch" in patch_result.stdout and "Reversed (or previously applied)" in patch_result.stdout and
                         "failed" not in patch_result.stdout.lower())
        logger.debug("Returned from dry run, processing results...")
        logger.debug(f"Dry run status: {dry_run_status}")

        # If patch indicates changes are already applied, return success
        if already_applied:
            logger.info("All changes are already applied")
            return {"status": "success", "details": {
                "succeeded": [],
                "failed": [],
                "already_applied": list(dry_run_status.keys()),
                "changes_written": False
            }}

        # Apply successful hunks with system patch if any
        # fixme: we should probably be iterating success only, but this will also hit already applied cases
        if any(success for success in dry_run_status.values()):
            logger.info(f"Applying successful hunks ({sum(1 for v in dry_run_status.values() if v)}/{len(dry_run_status)}) with system patch...")
            
            # Build patch command - exclude --ignore-whitespace for indentation changes
            patch_cmd = ['patch', '-p1', '--forward', '--no-backup-if-mismatch', '--reject-file=-', '--batch']
            if not has_indentation_changes:
                patch_cmd.append('--ignore-whitespace')
            patch_cmd.extend(['--verbose', '-i', '-'])
            
            patch_result = subprocess.run(
                patch_cmd,
                input=git_diff,
                encoding='utf-8',
                cwd=user_codebase_dir,
                capture_output=True,
                text=True,
                timeout=10
            )

            # Actually write the successful changes
            if "misordered hunks" in patch_result.stderr:
                logger.warning("Patch reported misordered hunks - falling back to difflib")
                # Skip to difflib application
                apply_diff_with_difflib(file_path, git_diff)
                return
            elif patch_result.returncode == 0:
                logger.info("Successfully applied some hunks with patch, writing changes")
                # Verify changes were actually written
                changes_written = True
            else:
                logger.warning("Patch application had mixed results")

            patch_output = patch_result.stdout
            logger.debug(f"Raw (system) patch stdout:\n{patch_output}")
            logger.debug(f"Raw (system) patch stdout:\n{patch_result.stderr}")
            hunk_status = parse_patch_output(patch_output)

        # Record results from patch stage
        for hunk_num, success in dry_run_status.items():
            if success:
                if "Reversed (or previously applied)" in patch_output and f"Hunk #{hunk_num}" in patch_output:
                    logger.info(f"Hunk #{hunk_num} was already applied")
                    results["already_applied"].append(hunk_num)
                else:
                    logger.info(f"Hunk #{hunk_num} applied successfully")
                    results["succeeded"].append(hunk_num)
                    changes_written = True
            else:
                logger.info(f"Hunk #{hunk_num} failed to apply")
                results["failed"].append(hunk_num)

        if results["succeeded"] or results["already_applied"]:
            logger.info(f"Successfully applied {len(results['succeeded'])} hunks, "
                      f"{len(results['already_applied'])} were already applied")
            changes_written = True

        # If any hunks failed, extract them to pass onto next pipeline stage
        if results["failed"]:
            logger.info(f"Extracting {len(results['failed'])} failed hunks for next stage")
            git_diff = extract_remaining_hunks(git_diff, {h: False for h in results["failed"]})
        else:
            logger.info("Exiting pipeline die to full success condition.")
            results["changes_written"] = changes_written
            return {"status": "success", "details": results}

        # Proceed with git apply if we have any failed hunks
        if results["failed"]:
            logger.debug("Some failed hunks reported, processing..")
            if not git_diff.strip():
                logger.warning("No valid hunks remaining to process")
                return {"status": "partial", "details": results}
            temp_path = None
            logger.info("Proceeding with git apply for remaining hunks")
            try:
                with tempfile.NamedTemporaryFile(mode='w', encoding='utf-8', suffix='.diff', delete=False) as temp_file:
                    temp_file.write(git_diff)
                    temp_path = temp_file.name

                git_result = subprocess.run(
                    ['git', 'apply', '--verbose', '--ignore-whitespace',
                     '--ignore-space-change', '--whitespace=nowarn',
                     '--check', temp_path],
                    cwd=user_codebase_dir,
                    capture_output=True,
                    text=True
                )

                # Debug log the complete git apply --check output
                logger.info("git apply --check stdout:")
                logger.info(git_result.stdout)
                logger.info("git apply --check stderr:")
                logger.info(git_result.stderr)
                logger.info("git apply --check return code: %d", git_result.returncode)

                git_result = subprocess.run(
                    ['git', 'apply', '--verbose', '--ignore-whitespace',
                     '--ignore-space-change', '--whitespace=nowarn',
                     '--reject', temp_path],
                    cwd=user_codebase_dir,
                    capture_output=True,
                    text=True
                )

                logger.debug(f"Git apply stdout:\n{git_result.stdout}")
                logger.debug(f"Git apply stderr:\n{git_result.stderr}")
                logger.debug(f"Git apply return code: {git_result.returncode}")

                if git_result.returncode == 0:
                    logger.info("Git apply succeeded")
                    # Move hunks from failed to succeeded
                    results["succeeded"].extend([h for h in hunk_status.keys() if hunk_status[h]])
                    changes_written = True
                    results["changes_written"] = changes_written
                    return {"status": "success", "details": results}
                elif "already applied" in git_result.stderr:
                    # Handle mixed case of already applied and other failures
                    logger.info("Found mix of already applied and other hunks")
                    for hunk_num in results["failed"][:]:
                        if str(hunk_num) in git_result.stderr and "already applied" in git_result.stderr:
                            results["failed"].remove(hunk_num)
                            results["already_applied"].append(hunk_num)
                            logger.info(f"Marking hunk {hunk_num} as already applied")
                        else:
                            # Keep in failed list to try with difflib
                            logger.info(f"Keeping hunk {hunk_num} for difflib attempt")
            finally:
                logger.info(f"After git apply: succeeded={len(results['succeeded'])}, "
                          f"failed={len(results['failed'])}, already_applied={len(results['already_applied'])}")
                if os.path.exists(temp_path):
                    os.unlink(temp_path)

            # If git apply failed (non-zero return code, including partial), try difflib with the same hunks we just tried
            logger.info("Attempting to apply changes with difflib")
            try:
                logger.info(f"Starting difflib application with diff content:\n{git_diff}")
                # Parse the remaining hunks for difflib
                if git_diff:
                    logger.debug(f"Passing to difflib:\n{git_diff}")
                    try:
                        apply_diff_with_difflib(file_path, git_diff)
                        # If difflib succeeds, move remaining failed hunks to succeeded
                        for hunk_num in results["failed"][:]:
                            results["failed"].remove(hunk_num)
                            results["succeeded"].append(hunk_num)
                        changes_written = True
                        results["changes_written"] = changes_written
                        return {"status": "success", "details": results}
                    except Exception as e:
                        if isinstance(e, PatchApplicationError) and e.details.get("type") == "already_applied":
                            # Move failed hunks to already_applied
                            for hunk_num in results["failed"][:]:
                                results["failed"].remove(hunk_num)
                                results["already_applied"].append(hunk_num)
                            results["changes_written"] = False
                            return {"status": "success", "details": results}
                        logger.error(f"Difflib application failed: {str(e)}")
                        raise
            except PatchApplicationError as e:
                logger.error(f"Difflib application failed: {str(e)}")
                if e.details.get("type") == "already_applied":
                    results["changes_written"] = False
                    return {"status": "success", "details": results}
                if changes_written:
                    # Return partial success with specific hunk details
                    return {"status": "partial", "details": {
                        "succeeded": results["succeeded"],
                        "failed": results["failed"]
                    }}
                raise
        else:
            logger.debug("Unreachable? No hunks reported failure, exiting pipeline after system patch stage.")

    except Exception as e:
        logger.error(f"Error applying patch: {str(e)}")
        raise
    finally:
        cleanup_patch_artifacts(user_codebase_dir, file_path)

    # Return final status
    results["changes_written"] = changes_written
    if len(results["failed"]) == 0:
        return {"status": "success", "details": results}
    elif changes_written:
        return {"status": "partial", "details": results}
    return {"status": "error", "details": results}
