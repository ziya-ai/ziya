"""
Pipeline manager for applying diffs.

This module provides the main entry point for the diff application pipeline,
coordinating the flow through system patch, git apply, difflib, and LLM resolver.
"""

import os
import re
import json
import shutil
import subprocess
import tempfile
import uuid
from typing import Dict, List, Any, Optional, Tuple

from app.utils.logging_utils import logger
from ..core.exceptions import PatchApplicationError
from ..file_ops.file_lock import diff_file_lock
from ..parsing.diff_parser import parse_unified_diff_exact_plus, extract_target_file_from_diff, split_combined_diff, restore_leading_slash
from ..parsing.diff_preprocessor import preprocess_diff
from ..validation.validators import is_new_file_creation, is_file_deletion, is_hunk_already_applied, normalize_line_for_comparison
from ..file_ops.file_handlers import (
    create_new_file, delete_file, cleanup_patch_artifacts, cleanup_workspace_artifacts,
    preserved_line_endings, write_preserving_line_endings,
)
from ..application.patch_apply import apply_diff_with_difflib, apply_diff_with_difflib_hybrid_forced, apply_diff_with_difflib_hybrid_forced_hunks
from ..application.git_diff import parse_patch_output

from .diff_pipeline import DiffPipeline, PipelineStage, HunkStatus, PipelineResult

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


def _partial_changes_file(file_path: str, partial_content) -> bool:
    """Whether a partial result from the difflib stage differs from the file.

    The applier reports "partial" whenever a hunk fails, also when every hunk
    failed and its partial content is the file as it was.  Writing that and
    setting changes_written reported a change where none was made.
    """
    if not partial_content:
        return False
    try:
        with open(file_path, "r", encoding="utf-8", newline="") as fh:
            current = fh.read()
    except (OSError, UnicodeDecodeError):
        return True
    return current.replace("\r\n", "\n") != str(partial_content).replace("\r\n", "\n")


def _run_language_validation(pipeline: "DiffPipeline", file_path: str, original_content: str) -> None:
    """
    Run post-patch language-level validation against ``file_path``.

    ``git apply --check`` and the difflib applicator only verify that
    hunks line up *structurally*.  A patch can apply cleanly and still
    produce a syntactically broken file (e.g. a Python f-string with
    an unclosed ``(``).  We catch that here by re-reading the
    post-patch content and running the language handler's
    ``verify_changes``; on failure we roll the file back to its
    pre-patch state and demote every succeeded hunk to ``failed`` so
    the apply prompt upstream is not surfaced for a change we know
    breaks the file.

    This helper is a no-op when no hunks succeeded or no changes were
    written — it is safe to call from every successful exit path of
    ``apply_diff_pipeline``.  It must never raise: language validation
    failures roll back; helper-internal errors are logged and swallowed.
    """
    if not (pipeline.result.succeeded_hunks and pipeline.result.changes_written):
        return
    try:
        from ..language_handlers import LanguageHandlerRegistry
        handler_class = LanguageHandlerRegistry.get_handler(file_path)
        try:
            with open(file_path, 'r', encoding='utf-8') as _f:
                post_patch_content = _f.read()
        except (OSError, UnicodeDecodeError) as _read_exc:
            logger.warning(f"Language validation skipped — could not re-read {file_path}: {_read_exc}")
            return
        is_valid, lang_err = handler_class.verify_changes(
            original_content, post_patch_content, file_path,
        )
        if is_valid:
            return
        # Language-agnostic gate on rollback: the application stage is not a
        # linter. If every succeeded hunk landed at an EXACT anchor
        # (system_patch / git_apply), the written output faithfully realizes the
        # diff the author wrote — any resulting syntactic invalidity is inherent
        # to that diff, not introduced by us, so we must NOT roll back. Only when
        # a FUZZY stage (difflib / LLM resolver) placed a hunk could the applier
        # itself have mislaid a line and corrupted the result; that is the only
        # case where post-hoc validity is our concern.
        exact_stages = {PipelineStage.SYSTEM_PATCH, PipelineStage.GIT_APPLY}
        applied_stages = {
            tracker.current_stage
            for tracker in pipeline.result.hunks.values()
            if tracker.status == HunkStatus.SUCCEEDED
        }
        used_fuzzy = any(stage not in exact_stages for stage in applied_stages)
        if not used_fuzzy:
            logger.info(
                f"Language validation found invalid syntax in {file_path}, but all "
                f"succeeded hunks applied at exact anchors "
                f"({[s.value for s in applied_stages] or 'none'}); treating the "
                f"invalidity as inherent to the diff and keeping the faithfully "
                f"applied result. ({lang_err})"
            )
            return
        logger.warning(f"Language validation failed for {file_path}: {lang_err}")
        # Roll the file back so the user is never left with broken code on disk.
        try:
            write_preserving_line_endings(file_path, original_content)
            logger.info(f"Rolled back {file_path} after language validation failure")
            pipeline.result.file_restored = True
        except OSError as _roll_exc:
            logger.error(f"Failed to roll back {file_path}: {_roll_exc}")
        # Demote every succeeded hunk to a language_validation failure so
        # downstream treats this as patch-failed.
        for hunk_id, tracker in pipeline.result.hunks.items():
            if tracker.status == HunkStatus.SUCCEEDED:
                tracker.status = HunkStatus.FAILED
                tracker.error_details = {
                    "error": "language_validation",
                    "message": lang_err or "language validator rejected the patched result",
                    "stage": "language_validation",
                }
        # ``succeeded_hunks`` / ``failed_hunks`` are read-only properties
        # derived from ``pipeline.result.hunks``; demoting every hunk above
        # already causes them to recompute to ``[]`` / all-ids respectively.
        # ``status`` is likewise recomputed by ``to_dict()`` from the hunk
        # statuses — once every hunk is FAILED the computed status is "error".
        pipeline.result.changes_written = False
        if hasattr(pipeline.result, "error"):
            pipeline.result.error = (
                f"Language validation rejected patched result: {lang_err}"
            )
    except ImportError:
        logger.debug("Language handlers not available — skipping post-patch validation")
    except Exception as _lang_exc:
        # Language validation must never crash the pipeline.
        logger.warning(f"Language validation skipped (error): {_lang_exc}")

def _norm_diff_path(p: str) -> str:
    p = os.path.normpath(p.strip())
    while p.startswith("./"):
        p = p[2:]
    return p


def select_diffs_for_target(individual_diffs: List[str], file_path: str) -> List[str]:
    """The diff blocks in a combined diff that belong to *file_path*.

    Tiers, the first non-empty one wins:
      1. exact path (after normalisation);
      2. path suffix at a separator boundary, in either direction, so an
         absolute *file_path* matches a project-relative block and a bare
         ``name.py`` block still matches;
      3. basename only, when no block names a compatible path.

    Before tiering, a basename match was accepted alongside exact ones, so
    ``app/config/write_policy.py`` and ``app/mcp_servers/write_policy.py``
    in one combined diff were merged and applied to whichever file was the
    target.
    """
    target = _norm_diff_path(file_path)
    base = os.path.basename(target)
    exact: List[str] = []
    suffix: List[str] = []
    basename: List[str] = []
    for diff in individual_diffs:
        dt = extract_target_file_from_diff(diff)
        if not dt:
            continue
        dt = _norm_diff_path(dt)
        if dt == target:
            exact.append(diff)
        elif target.endswith(os.sep + dt) or dt.endswith(os.sep + target):
            suffix.append(diff)
        elif os.path.basename(dt) == base:
            basename.append(diff)
    return exact or suffix or basename


def apply_diff_pipeline(git_diff: str, file_path: str, request_id: Optional[str] = None, skip_already_applied_check: bool = False, user_codebase_dir: Optional[str] = None) -> Dict[str, Any]:
    """Thin lock-acquiring wrapper around the diff-application pipeline.

    PenPal #124 [CWE-667]: /api/apply-changes dispatches this via
    run_in_threadpool, so concurrent requests against the same file run the
    unlocked read-modify-write cycle on separate threads (even under the
    default single-worker uvicorn) and the last writer silently clobbers the
    first. Hold a per-file lock across the whole pipeline. The lock is
    reentrant on this thread (is_singleton), so the reverse pipeline's
    Stage 4, which calls back into this function on the same thread and file,
    re-enters rather than self-deadlocking.
    """
    # An unterminated diff text makes the system patch stage silently join its
    # last '+' line with the following file line (see terminate_diff_text).
    from app.utils.diff_utils.core.text_normalization import terminate_diff_text
    git_diff = terminate_diff_text(git_diff)
    with diff_file_lock(file_path):
        result = _apply_diff_pipeline_locked(
            git_diff, file_path, request_id=request_id,
            skip_already_applied_check=skip_already_applied_check,
            user_codebase_dir=user_codebase_dir,
        )
    _fire_post_apply_hooks(result, file_path, user_codebase_dir)
    return result


def _fire_post_apply_hooks(result: Any, file_path: str, user_codebase_dir: Optional[str]) -> None:
    """``post_apply`` lifecycle hooks (app/utils/lifecycle_hooks.py) once a
    diff has changed the file.  Awaited hooks' feedback is attached to the
    result as ``hook_feedback``; a hook failure never fails the apply."""
    try:
        if not (isinstance(result, dict) and result.get("changes_written")):
            return
        from app.utils import lifecycle_hooks
        root = user_codebase_dir
        if not root:
            from app.context import get_project_root_or_none
            root = get_project_root_or_none()
        if not root:
            return
        abs_path = file_path if os.path.isabs(file_path) else os.path.join(root, file_path)
        outcomes = lifecycle_hooks.fire(
            "post_apply", {"file": abs_path, "source": "diff"}, project_root=root,
        )
        if outcomes:
            result["hook_feedback"] = lifecycle_hooks.feedback_text(outcomes)
    except Exception as e:  # noqa: BLE001 -- hooks are observers of the apply
        logger.warning(f"post_apply hooks failed for {file_path}: {e}")

def clean_duplicate_headers(diff_content: str) -> str:
    """
    Clean up duplicate header lines in a diff that can cause 'trailing garbage' errors.
    
    Args:
        diff_content: The diff content to clean
        
    Returns:
        The cleaned diff content
    """
    lines = diff_content.splitlines()
    cleaned_lines = []
    seen_headers = set()
    
    for line in lines:
        # Dedupe WITHIN one file block only.  A combined diff that carries
        # the same file in several ``diff --git`` blocks (a model emitting one
        # block per hunk) repeats identical ---/+++ lines legitimately; with
        # a text-wide set the later blocks lost their file headers,
        # split_combined_diff could not attach their hunks to a file, and
        # every hunk after the first was silently dropped
        # (markdown_renderer_fence_lookahead_false_applied).
        if line.startswith('diff --git '):
            seen_headers = set()
        # Skip duplicate +++ or --- lines
        if line.startswith('+++ ') or line.startswith('--- '):
            if line in seen_headers:
                continue
            seen_headers.add(line)
        
        cleaned_lines.append(line)
    
    cleaned = '\n'.join(cleaned_lines)
    # Preserve the input's trailing-newline property. splitlines()/join drops a
    # trailing newline, which is load-bearing downstream: when a diff's final
    # line is an addition replacing the file's last line, the OS patch binary
    # reads a missing terminating newline as "no newline at end of file" and
    # writes the target without its trailing newline, silently corrupting it.
    if diff_content.endswith('\n') and cleaned and not cleaned.endswith('\n'):
        cleaned += '\n'
    return cleaned

def _apply_diff_pipeline_locked(git_diff: str, file_path: str, request_id: Optional[str] = None, skip_already_applied_check: bool = False, user_codebase_dir: Optional[str] = None) -> Dict[str, Any]:
    """
    Apply a git diff using a structured pipeline approach.
    
    This function manages the flow through the various stages of diff application:
    1. System patch (using the patch command)
    2. Git apply (using git apply)
    3. Difflib (using Python's difflib)
    4. LLM resolver (for complex cases)
    
    Each hunk is tracked through the pipeline, with its status updated at each stage.
    
    Args:
        git_diff: The git diff to apply
        file_path: Path to the target file
        request_id: (Optional) request ID for tracking
        skip_already_applied_check: If True, skip the "already applied" detection (useful for reverse diffs)
        user_codebase_dir: (Optional) authoritative project root resolved by the
            caller (e.g. from the request body's projectRoot). When provided this
            overrides the request-scoped ContextVar / ZIYA_USER_CODEBASE_DIR env
            fallback, which can point at a different tree (e.g. the server's launch
            directory) and cause files to be written to the wrong root.
        
    Returns:
        A dictionary with the result of the pipeline
    """
    logger.debug(f"Starting diff pipeline for {file_path}")
    
    # Initialize the pipeline
    pipeline = DiffPipeline(file_path, git_diff)

    if not request_id:
        logger.warning("No request ID provided to pipeline, this should not happen")
        request_id = str(uuid.uuid4())

    pipeline.result.request_id = request_id
    pipeline.update_stage(PipelineStage.INIT)
    
    # Clean up duplicate headers in the diff
    git_diff = clean_duplicate_headers(git_diff)
    pipeline.current_diff = git_diff
    
    # Split combined diffs if present
    logger.debug(f"Original diff first 10 lines:\n{git_diff.splitlines()[:10]}")
    individual_diffs = split_combined_diff(git_diff)
    logger.debug(f"Number of individual diffs: {len(individual_diffs)}")
    if len(individual_diffs) > 0:
        logger.debug(f"First individual diff first 10 lines:\n{individual_diffs[0].splitlines()[:10]}")
    
    if len(individual_diffs) > 1:
        # Find the diff block(s) for our target file.  See
        # select_diffs_for_target: a basename match is only a fallback, so
        # app/config/write_policy.py never absorbs app/mcp_servers/write_policy.py.
        matching_diffs = select_diffs_for_target(individual_diffs, file_path)

        if matching_diffs:
            if len(matching_diffs) > 1:
                logger.debug(
                    f"Found {len(matching_diffs)} separate diff blocks for "
                    f"{file_path}; merging into one before applying."
                )
                # Keep the full first block (header + hunks) and extract only
                # the hunk sections (lines starting with @@) from subsequent
                # blocks. Naively joining all blocks re-introduces the extra
                # diff --git / --- / +++ header lines as content, which the
                # parser treats as addition lines and writes into the file.
                def _extract_hunks(diff_block: str) -> str:
                    lines = diff_block.splitlines(keepends=True)
                    hunk_lines = []
                    in_hunk = False
                    for line in lines:
                        if line.startswith('@@'):
                            in_hunk = True
                        if in_hunk:
                            hunk_lines.append(line)
                    return ''.join(hunk_lines)
                merged = matching_diffs[0].rstrip()
                for extra in matching_diffs[1:]:
                    merged += '\n' + _extract_hunks(extra)
                git_diff = merged
            else:
                git_diff = matching_diffs[0]
            logger.debug(f"Found matching diff for target file: {file_path}")
            pipeline.current_diff = git_diff
            # The stages do not read current_diff: extract_remaining_hunks()
            # feeds them original_diff, which until here was still the raw
            # multi-block text.  Left unmerged, the second block's
            # ``--- a/`` / ``+++ b/`` header lines were parsed as hunk
            # content and written into the file verbatim
            # (markdown_renderer_fence_lookahead_false_applied).
            pipeline.original_diff = git_diff
        else:
            logger.warning(f"No matching diff found for target file: {file_path}")
            logger.debug(f"Available diff targets: {[extract_target_file_from_diff(d) for d in individual_diffs]}")
    
    # Get the base directory
    # Prefer the root the caller resolved (request body projectRoot). Only fall
    # back to the request-scoped ContextVar / env when the caller didn't supply
    # one, since those can resolve to a different tree than the active project.
    if not user_codebase_dir:
        try:
            from app.context import get_project_root_or_none
            user_codebase_dir = get_project_root_or_none() or os.environ.get("ZIYA_USER_CODEBASE_DIR")
        except ImportError:
            user_codebase_dir = os.environ.get("ZIYA_USER_CODEBASE_DIR")
    if not user_codebase_dir:
        error = "ZIYA_USER_CODEBASE_DIR environment variable is not set"
        logger.error(error)
        pipeline.complete(error=error)
        return pipeline.result.to_dict()
    
    # Extract target file path if not provided
    if not file_path:
        for line in git_diff.splitlines():
            if line.startswith('+++ b/'):
                # Deterministic restore (root allowlist, not disk state): an
                # absolute target stays absolute; anything else is resolved
                # under the project root.
                restored = restore_leading_slash(line[6:])
                file_path = restored if restored.startswith('/') else os.path.join(user_codebase_dir, restored)
                break
            elif line.startswith('diff --git'):
                _, _, path = line.partition(' b/')
                restored = restore_leading_slash(path)
                file_path = restored if restored.startswith('/') else os.path.join(user_codebase_dir, restored)
                pipeline.file_path = file_path
                pipeline.result.file_path = file_path
                break
        
        if not file_path:
            error = "Could not determine target file path"
            logger.error(error)
            pipeline.complete(error=error)
            return pipeline.result.to_dict()
    
    # Handle new file creation
    diff_lines = git_diff.splitlines()
    if is_new_file_creation(diff_lines):
        try:
            # Preprocess before creating so _recount_hunks corrects any
            # LLM-generated hunk header counts before create_new_file reads
            # expected_lines from them.  Without this, the warning fires on
            # almost every new-file diff because the LLM count is unreliable.
            preprocessed, _ = preprocess_diff(git_diff)
            if preprocessed != git_diff:
                logger.info("diff_preprocessor: new-file diff sanitized before creation")
                git_diff = preprocessed
                diff_lines = git_diff.splitlines()
            create_new_file(git_diff, user_codebase_dir)
            cleanup_patch_artifacts(user_codebase_dir, file_path)
            
            # Create a synthetic hunk for the file creation to track success
            synthetic_hunk = {
                'number': 1,
                'old_start': 0,
                'old_count': 0,
                'new_start': 1,
                'new_count': len([line for line in diff_lines if line.startswith('+') and not line.startswith('+++')]),
                'header': '@@ -0,0 +1,{} @@'.format(len([line for line in diff_lines if line.startswith('+') and not line.startswith('+++')])),
                'old_block': [],
                'new_lines': [line[1:] for line in diff_lines if line.startswith('+') and not line.startswith('+++')]
            }
            
            # Initialize the pipeline with the synthetic hunk
            pipeline.initialize_hunks([synthetic_hunk])
            pipeline.update_hunk_status(1, PipelineStage.SYSTEM_PATCH, HunkStatus.SUCCEEDED)
            
            pipeline.result.changes_written = True
            pipeline.result.is_new_file = True  # Mark as new file creation (not safely reversible)
            pipeline.complete()
            return pipeline.result.to_dict()
        except Exception as e:
            error = f"Error creating new file: {str(e)}"
            logger.error(error)
            pipeline.complete(error=error)
            return pipeline.result.to_dict()
    
    # Handle file deletion
    if is_file_deletion(diff_lines):
        try:
            deleted_path = delete_file(git_diff, user_codebase_dir)
            cleanup_patch_artifacts(user_codebase_dir, file_path)

            # Build a synthetic hunk to track success
            removed_lines = [
                line[1:] for line in diff_lines
                if line.startswith('-') and not line.startswith('---')
            ]
            synthetic_hunk = {
                'number': 1,
                'old_start': 1,
                'old_count': len(removed_lines),
                'new_start': 0,
                'new_count': 0,
                'header': f'@@ -1,{len(removed_lines)} +0,0 @@',
                'old_block': removed_lines,
                'new_lines': []
            }
            pipeline.initialize_hunks([synthetic_hunk])
            pipeline.update_hunk_status(1, PipelineStage.SYSTEM_PATCH, HunkStatus.SUCCEEDED)

            pipeline.result.changes_written = True
            pipeline.result.is_deletion = True
            pipeline.result.file_path = deleted_path
            pipeline.result.status = "success"
            pipeline.complete()
            return pipeline.result.to_dict()
        except Exception as e:
            error = f"Error deleting file: {str(e)}"
            logger.error(error)
            pipeline.complete(error=error)
            return pipeline.result.to_dict()

    # Parse the hunks to track
    try:
        # Undo the backslash-backtick transport escaping the model is told to
        # preserve ("Backticks in code context are escaped as \`").  The
        # frontend forwards the fence verbatim and until now only the difflib
        # stage's parser unescaped it, so a diff touching any line with a
        # backtick (every markdown table in a docs repo) failed `patch` and
        # `git apply` on a context mismatch and reached difflib with its last
        # chance.  Ground the decision in the file so a JS template literal's
        # genuine \` is left alone; the same helper and rule the parser uses.
        try:
            from ..parsing.diff_parser import unescape_backticks_from_llm
            _bt_file_content = None
            if os.path.isfile(file_path):
                with open(file_path, 'r', encoding='utf-8', errors='replace') as _bf:
                    _bt_file_content = _bf.read()
            _unescaped = unescape_backticks_from_llm(git_diff, file_content=_bt_file_content)
            if _unescaped != git_diff:
                logger.info("Unescaped backslash-backtick transport escaping before pipeline entry")
                git_diff = _unescaped
                pipeline.current_diff = git_diff
                pipeline.original_diff = git_diff
        except Exception as _bt_e:
            logger.debug(f"backtick unescape skipped: {_bt_e}")

        # Repair "idempotent additions": lines marked '+' that already exist in
        # the target file, which offset a hunk's old-side and can cause silent
        # misplacement when adjacent hunks are structurally similar. Runs before
        # preprocess_diff so the repaired text flows through every stage.
        # Conservative: only rewrites hunks that don't already match, and only
        # when a single non-blank promotion yields a unique file match.
        try:
            from ..application.git_diff import _repair_idempotent_additions
            git_diff = _repair_idempotent_additions(git_diff, file_path)
            pipeline.current_diff = git_diff
        except Exception as _rep_e:
            logger.debug(f"idempotent-addition repair skipped: {_rep_e}")

        # Preprocess: fix additive-insert-instead-of-replace and wrong hunk counts
        preprocessed, additive_converted = preprocess_diff(git_diff)
        if preprocessed != git_diff:
            logger.info("diff_preprocessor: diff was sanitized before pipeline entry")
            git_diff = preprocessed
            pipeline.current_diff = git_diff
            # Only the additive-to-replace conversion is propagated to
            # original_diff (which extract_remaining_hunks() feeds to the
            # git_apply and difflib stages). The recount pass carries
            # heuristics (blank-removal insertion, truncated-header handling)
            # that are tuned for the system-patch stage and regress git apply
            # when handed to it wholesale (MRE_hunk_header_parsing_error,
            # mcp_registry_test_connection, prompts_manager_log_level_change).
            # Header-count exactness for git is enforced separately, in
            # sanitize_patch_for_git_apply, as a pure recount.
            if additive_converted:
                pipeline.original_diff = git_diff

        # The one count correction that IS safe for every stage: a header that
        # declares more lines than its body has.  Left in place it makes the
        # hunk parser read past the hunk (into the next block's +++ header)
        # and the single-hunk path mistake the hunk for a whole-file
        # replacement.  Pure and direction-limited, so it carries none of the
        # heuristics the comment above keeps away from original_diff.
        from ..parsing.diff_preprocessor import lower_overcounted_hunk_headers
        _lowered = lower_overcounted_hunk_headers(pipeline.original_diff)
        if _lowered != pipeline.original_diff:
            logger.info("diff_preprocessor: lowered over-counted hunk header(s) for the apply stages")
            pipeline.original_diff = _lowered

        logger.debug(f"Before parsing hunks, git_diff first 10 lines:\n{git_diff.splitlines()[:10]}")
        hunks = list(parse_unified_diff_exact_plus(git_diff, file_path))

        # Guard against silent no-op "success" on unparseable diffs. If the
        # parser yields zero hunks but the diff actually carries change lines
        # (+/- that aren't file headers), the hunk header was malformed — e.g.
        # a bare "@@ def foo" that escaped frontend synthesis. Without this
        # guard the pipeline reports status=already_applied / is_success=True
        # while writing nothing, masking the failure. Treat it as an error.
        if not hunks:
            change_lines = [
                ln for ln in git_diff.splitlines()
                if (ln.startswith('+') and not ln.startswith('+++'))
                or (ln.startswith('-') and not ln.startswith('---'))
            ]
            if change_lines:
                error = (
                    "Diff parsed to zero hunks despite containing "
                    f"{len(change_lines)} change line(s) — malformed or missing "
                    "hunk header (expected '@@ -n,m +n,m @@')."
                )
                logger.error(error)
                pipeline.complete(error=error)
                return pipeline.result.to_dict()

        pipeline.initialize_hunks(hunks)
        
        # Check for whitespace-only changes
        from ..application.whitespace_handler import is_whitespace_only_diff
        whitespace_only_hunks = []
        for i, h in enumerate(hunks):
            if is_whitespace_only_diff(h):
                whitespace_only_hunks.append(i+1)  # 1-based indexing for hunk IDs
        
        if whitespace_only_hunks:
            logger.info(f"Detected whitespace-only changes in hunks: {whitespace_only_hunks}")
    except Exception as e:
        error = f"Error parsing diff: {str(e)}"
        logger.error(error)
        pipeline.complete(error=error)
        return pipeline.result.to_dict()
    
    # Read original content before any modifications
    try:
        with open(file_path, 'r', encoding='utf-8') as f:
            original_content = f.read()
            original_lines = original_content.splitlines(True)  # Keep line endings
    except FileNotFoundError:
        original_content = ""
        original_lines = []
    
    # Check if file exists before attempting patch
    if not os.path.exists(file_path) and not is_new_file_creation(diff_lines):
        error = f"Target file does not exist: {file_path}"
        mark_all_hunks_as_failed(pipeline, error, "file_not_found")
        logger.error(error)
        pipeline.complete(error=error)
        return pipeline.result.to_dict()
    
    # If force difflib flag is set, skip system patch and git apply
    if os.environ.get('ZIYA_FORCE_DIFFLIB'):
        logger.info("Force difflib mode enabled, bypassing system patch and git apply")
        pipeline.update_stage(PipelineStage.DIFFLIB)
        difflib_result = run_difflib_stage(pipeline, file_path, git_diff, original_lines)
        
        # Complete the pipeline and return the proper result dictionary
        if difflib_result:
            pipeline.result.changes_written = True
        
        # Set the final status based on hunk results
        if all(tracker.status in (HunkStatus.SUCCEEDED, HunkStatus.ALREADY_APPLIED) 
               for tracker in pipeline.result.hunks.values()):
            # Distinguish "all already applied" (no-op) from "some succeeded"
            if all(tracker.status == HunkStatus.ALREADY_APPLIED
                   for tracker in pipeline.result.hunks.values()):
                pipeline.result.status = "already_applied"
            else:
                pipeline.result.status = "success"
        elif any(tracker.status == HunkStatus.SUCCEEDED 
                for tracker in pipeline.result.hunks.values()):
            pipeline.result.status = "partial"
        else:
            pipeline.result.status = "error"
            
        pipeline.complete()
        return pipeline.result.to_dict()
    
    # Stage 1: System Patch
    pipeline.update_stage(PipelineStage.SYSTEM_PATCH)
    system_patch_result = run_system_patch_stage(pipeline, user_codebase_dir, git_diff)
    
    # Try applying hunks separately that matched but weren't applied due to all-or-nothing behavior
    from ..application.separate_hunk_apply import try_separate_hunks
    
    # Skip separate hunk application - it's interfering with normal system patch
    logger.info("Skipping separate hunk application to allow normal system patch behavior")
    
    # If all hunks succeeded or were already applied, we're done
    if all(tracker.status in (HunkStatus.SUCCEEDED, HunkStatus.ALREADY_APPLIED) 
           for tracker in pipeline.result.hunks.values()):
        # Distinguish "all already applied" (no-op, double-apply) from "some succeeded".
        # On a second apply, every hunk is ALREADY_APPLIED and the caller expects status
        # 'already_applied' rather than 'success' so downstream logic can treat it as a no-op.
        if all(tracker.status == HunkStatus.ALREADY_APPLIED
               for tracker in pipeline.result.hunks.values()):
            pipeline.result.status = "already_applied"
        else:
            pipeline.result.status = "success"
        # Only mark changes as written if system patch actually succeeded
        # System patch has all-or-nothing behavior - if any hunk fails, no changes are written
        if system_patch_result:
            pipeline.result.changes_written = True
        _run_language_validation(pipeline, file_path, original_content)
        pipeline.complete()
        return pipeline.result.to_dict()
    
    # Stage 2: Git Apply (for hunks that failed in system patch)
    pipeline.update_stage(PipelineStage.GIT_APPLY)
    remaining_diff = pipeline.extract_remaining_hunks()
    
    if not remaining_diff.strip():
        logger.warning("No valid hunks remaining to process")
        if pipeline.result.changes_written or pipeline.result.succeeded_hunks:
            _run_language_validation(pipeline, file_path, original_content)
            pipeline.complete()
            return pipeline.result.to_dict()
        else:
            pipeline.complete(error="No hunks were applied")
            return pipeline.result.to_dict()
    
    # Check for problematic patterns that git apply handles poorly
    if "\\ No newline at end of file" in remaining_diff:
        logger.info("Detected 'No newline at end of file' pattern - skipping git apply due to known issues")
        # Mark all pending hunks as failed so they go to difflib
        for hunk_id, tracker in pipeline.result.hunks.items():
            if tracker.status == HunkStatus.PENDING:
                pipeline.update_hunk_status(
                    hunk_id=hunk_id,
                    stage=PipelineStage.GIT_APPLY,
                    status=HunkStatus.FAILED,
                    error_details={"error": "skipped due to newline at EOF issue"}
                )
        git_apply_result = False
    else:
        git_apply_result = run_git_apply_stage(pipeline, user_codebase_dir, remaining_diff)
    
    # After git_apply, check which hunks are now in the file and mark as SUCCEEDED
    if git_apply_result:
        try:
            with open(file_path, 'r', encoding='utf-8') as f:
                post_git_apply_content = f.read()
            
            # If content changed, git_apply applied some hunks
            if post_git_apply_content != original_content:
                post_git_apply_lines = post_git_apply_content.splitlines(True)
                logger.info(f"Git apply modified file, checking which hunks were applied")
                
                # Check each pending hunk to see if it's now in the file
                for hunk_id, tracker in pipeline.result.hunks.items():
                    logger.info(f"Checking hunk #{hunk_id}: status={tracker.status.value}")
                    if tracker.status == HunkStatus.PENDING:
                        # Get the hunk data
                        hunk_data = tracker.hunk_data
                        if hunk_data:
                            # Check if this hunk is now in the file
                            # Use old_start as the position hint
                            pos = hunk_data.get('old_start', 1) - 1  # Convert to 0-indexed
                            is_applied = is_hunk_already_applied(post_git_apply_lines, hunk_data, pos)
                            logger.info(f"Hunk #{hunk_id} at pos {pos}: is_applied={is_applied}")
                            if is_applied:
                                # Mark as succeeded by git_apply
                                pipeline.update_hunk_status(
                                    hunk_id=hunk_id,
                                    stage=PipelineStage.GIT_APPLY,
                                    status=HunkStatus.SUCCEEDED
                                )
                                logger.info(f"Hunk #{hunk_id} was successfully applied by git_apply")
        except Exception as e:
            logger.warning(f"Failed to verify git_apply results: {e}")
    
    # If all hunks succeeded or were already applied, we're done
    if all(tracker.status in (HunkStatus.SUCCEEDED, HunkStatus.ALREADY_APPLIED) 
           for tracker in pipeline.result.hunks.values()):
        if all(tracker.status == HunkStatus.ALREADY_APPLIED
               for tracker in pipeline.result.hunks.values()):
            pipeline.result.status = "already_applied"
        else:
            pipeline.result.status = "success"
        # Only mark changes as written if git apply actually succeeded
        if git_apply_result:
            pipeline.result.changes_written = True
        _run_language_validation(pipeline, file_path, original_content)
        pipeline.complete()
        return pipeline.result.to_dict()
    
    # Stage 3: Difflib (for hunks that failed in git apply)
    pipeline.update_stage(PipelineStage.DIFFLIB)
    
    # Reset all failed hunks to pending so they can be processed by difflib
    # This ensures that hunks that failed in git_apply are still attempted with difflib
    reset_count = pipeline.reset_failed_hunks_to_pending()
    if reset_count > 0:
        logger.info(f"Reset {reset_count} failed hunks to pending for difflib stage")
    
    # Now extract the remaining hunks (which should include the reset failed hunks)
    remaining_diff = pipeline.extract_remaining_hunks()
    
    if not remaining_diff.strip():
        logger.warning("No valid hunks remaining to process after git apply")
        if pipeline.result.changes_written or pipeline.result.succeeded_hunks:
            _run_language_validation(pipeline, file_path, original_content)
            pipeline.complete()
            return pipeline.result.to_dict()
        else:
            pipeline.complete(error="No hunks were applied")
            return pipeline.result.to_dict()
    
    # Read the current content after previous stages
    try:
        with open(file_path, 'r', encoding='utf-8') as f:
            current_content = f.read()
            current_lines = current_content.splitlines(True)  # Keep line endings
    except FileNotFoundError:
        current_content = ""
        current_lines = []
    
    # Check if content has changed from original
    content_changed = current_content != original_content
    logger.info(f"DEBUG: content_changed={content_changed}, original_len={len(original_content)}, current_len={len(current_content)}")
    if content_changed:
        pipeline.result.changes_written = True
        logger.info("File was modified by previous stages - hunks found in file will be marked as SUCCEEDED")
    
    difflib_result = run_difflib_stage(pipeline, file_path, remaining_diff, current_lines, content_changed)
    
    # Stage 4: LLM Resolver (stub for now)
    # This would be implemented in the future to handle complex cases
    
    # Update all hunks to FAILED if they're still PENDING at the end
    for hunk_id, tracker in pipeline.result.hunks.items():
        if tracker.status == HunkStatus.PENDING:
            pipeline.update_hunk_status(
                hunk_id=hunk_id,
                stage=pipeline.current_stage,
                status=HunkStatus.FAILED,
                error_details={"error": "Failed to apply hunk in all stages"}
            )
    
    # If no hunks succeeded and no changes were written, set the error
    if not pipeline.result.succeeded_hunks and not pipeline.result.already_applied_hunks and not pipeline.result.changes_written:
        pipeline.complete(error="Failed to apply changes: all hunks failed")
        pipeline.result.status = "error"
    else:
        # If we have a mix of succeeded and failed hunks, explicitly set partial status
        if pipeline.result.succeeded_hunks and pipeline.result.failed_hunks:
            logger.info("Mixed results: some hunks succeeded, some failed")
            pipeline.result.status = "partial"
        elif pipeline.result.succeeded_hunks or pipeline.result.already_applied_hunks:
            logger.info("All processed hunks succeeded")
            if pipeline.result.already_applied_hunks and not pipeline.result.succeeded_hunks:
                # All hunks were already applied — report already_applied (no-op, double-apply).
                pipeline.result.status = "already_applied"
            else:
                pipeline.result.status = "success"
        pipeline.complete()
    
    # Compact per-hunk summary (DEBUG) + one-line result (DEBUG)
    for hunk_id, tracker in pipeline.result.hunks.items():
        stage = tracker.current_stage.value
        status = tracker.status.value
        extra = ""
        if tracker.confidence > 0:
            extra += f" conf={tracker.confidence:.2f}"
        if tracker.status == HunkStatus.FAILED and tracker.error_details:
            err_msg = str(tracker.error_details.get('error', ''))[:80]
            extra += f" err={err_msg}"
        logger.debug(f"  hunk #{hunk_id}: {status} @ {stage}{extra}")
    
    n_ok = len(pipeline.result.succeeded_hunks)
    n_fail = len(pipeline.result.failed_hunks)
    n_skip = len(pipeline.result.already_applied_hunks)
    logger.debug(f"📋 Diff result: {n_ok} applied, {n_fail} failed, {n_skip} already applied — {os.path.basename(file_path)}")
    
    # Stage 5 — language-level validation against the post-patch file.
    # See ``_run_language_validation`` for rationale.  This is also
    # invoked at every successful early-exit site above so the fast
    # paths get the same protection as the fallthrough path.
    _run_language_validation(pipeline, file_path, original_content)

    final_result_dict = pipeline.result.to_dict()

    # Clean up any .rej files from workspace root
    cleanup_workspace_artifacts()
        
    return final_result_dict

def apply_patch_directly(pipeline: DiffPipeline, user_codebase_dir: str, git_diff: str, has_indentation_changes: bool = False) -> bool:
    """
    Apply patch directly without dry-run for small diffs (optimization).
    
    Args:
        pipeline: The diff pipeline
        user_codebase_dir: The base directory of the user's codebase
        git_diff: The git diff to apply
        has_indentation_changes: Whether the diff contains indentation-only changes
        
    Returns:
        True if any changes were written, False otherwise
    """
    logger.debug("Applying patch directly without dry-run")
    
    # CRITICAL: Correct line numbers before applying
    file_path = pipeline.file_path
    if os.path.exists(file_path):
        with open(file_path, 'r', encoding='utf-8') as f:
            file_lines = f.read().splitlines()
        
        from ..application.hunk_line_correction import correct_hunk_line_numbers
        from ..application.overlapping_hunks_fix import fix_overlapping_hunks
        
        hunks = list(parse_unified_diff_exact_plus(git_diff, file_path))
        
        # Fix overlapping hunks before correction
        original_file_content = '\n'.join(file_lines)
        hunks = fix_overlapping_hunks(hunks, original_file_content)
        
        corrected_hunks, skipped_hunk_numbers = correct_hunk_line_numbers(hunks, file_lines)
        
        # Mark skipped hunks as failed
        for hunk_num in skipped_hunk_numbers:
            pipeline.update_hunk_status(
                hunk_id=hunk_num,
                stage=PipelineStage.SYSTEM_PATCH,
                status=HunkStatus.FAILED,
                error_details={"error": "Hunk skipped due to low confidence to prevent corruption"}
            )
        
        # Update pipeline hunk_data with corrected hunks (includes confidence metadata)
        for i, corrected_hunk in enumerate(corrected_hunks, 1):
            if i in pipeline.result.hunks:
                conf = corrected_hunk.get('correction_confidence', 'MISSING')
                pipeline.result.hunks[i].hunk_data = corrected_hunk
        
        # Check if all hunks are already applied before attempting to apply
        from ..validation.validators import detect_malformed_state
        _precheck_file_normalized = [normalize_line_for_comparison(l) for l in file_lines]
        all_already_applied = True
        for hunk in corrected_hunks:
            # For corrected hunks, check at the corrected position and nearby
            # Get the corrected position (1-based from hunk, convert to 0-based)
            corrected_pos = hunk.get('old_start', 1) - 1
            _hunk_malformed = detect_malformed_state(file_lines, hunk)
            
            # Check at corrected position first
            hunk_applied = is_hunk_already_applied(
                file_lines, hunk, corrected_pos,
                _malformed=_hunk_malformed, _file_normalized=_precheck_file_normalized)
            
            # If not applied at corrected position, search nearby (within 20 lines)
            if not hunk_applied:
                search_range = 20
                start_pos = max(0, corrected_pos - search_range)
                end_pos = min(len(file_lines), corrected_pos + search_range)
                
                for pos in range(start_pos, end_pos):
                    if is_hunk_already_applied(
                            file_lines, hunk, pos,
                            _malformed=_hunk_malformed, _file_normalized=_precheck_file_normalized):
                        hunk_applied = True
                        logger.info(f"Hunk #{hunk.get('number')} is already applied at position {pos} (searched near {corrected_pos})")
                        break
            else:
                logger.info(f"Hunk #{hunk.get('number')} is already applied at corrected position {corrected_pos}")
            
            if not hunk_applied:
                all_already_applied = False
                break
        
        if all_already_applied:
            logger.info("All hunks are already applied - skipping patch application")
            # Mark all hunks as already applied
            for hunk in corrected_hunks:
                pipeline.update_hunk_status(hunk.get('number'), PipelineStage.SYSTEM_PATCH, HunkStatus.ALREADY_APPLIED)
            pipeline.complete()
            return False  # No changes written
        
        if corrected_hunks != hunks:
            logger.info("Correcting hunk line numbers before applying patch")
            # Rebuild diff with corrected line numbers AND counts (only when counts would cause line loss)
            diff_lines = git_diff.splitlines()
            hunk_index = 0
            for i, line in enumerate(diff_lines):
                if line.startswith('@@'):
                    if hunk_index < len(corrected_hunks):
                        hunk = corrected_hunks[hunk_index]
                        
                        # Only correct if this hunk's line numbers were corrected
                        if hunk.get('line_number_corrected'):
                            # Count actual lines in this hunk from the diff
                            context_count = 0
                            add_count = 0
                            remove_count = 0
                            j = i + 1
                            while j < len(diff_lines):
                                next_line = diff_lines[j]
                                if next_line.startswith('@@') or next_line.startswith('diff '):
                                    break
                                if next_line.startswith(' '):
                                    context_count += 1
                                elif next_line.startswith('+') and not next_line.startswith('+++'):
                                    add_count += 1
                                elif next_line.startswith('-') and not next_line.startswith('---'):
                                    remove_count += 1
                                j += 1
                            
                            actual_old_count = context_count + remove_count
                            actual_new_count = context_count + add_count
                            header_new_count = hunk.get('new_count', 0)
                            
                            # Only fix if new_count is too small (would cause patch to drop lines)
                            if header_new_count < actual_new_count:
                                new_header = f"@@ -{hunk['old_start']},{actual_old_count} +{hunk['new_start']},{actual_new_count} @@"
                                diff_lines[i] = new_header
                                logger.debug(f"Corrected hunk {hunk_index + 1} count: {header_new_count} -> {actual_new_count} (was too small)")
                            else:
                                # Just update line numbers, keep original counts
                                new_header = f"@@ -{hunk['old_start']},{hunk.get('old_count', 0)} +{hunk['new_start']},{hunk.get('new_count', 0)} @@"
                                diff_lines[i] = new_header
                        hunk_index += 1
            git_diff = '\n'.join(diff_lines)
            if git_diff and not git_diff.endswith('\n'):
                git_diff += '\n'
            logger.debug(f"Corrected diff last 100 chars: {repr(git_diff[-100:])}")
    
    # CRITICAL: Check for ambiguous context before applying
    
    file_path = pipeline.file_path
    logger.debug(f"Checking for ambiguous context in {file_path}")
    if os.path.exists(file_path):
        with open(file_path, 'r', encoding='utf-8') as f:
            file_lines = f.read().splitlines(True)
        
        normalized_file = [normalize_line_for_comparison(line) for line in file_lines]
        hunks = list(parse_unified_diff_exact_plus(git_diff, file_path))
        logger.debug(f"Parsed {len(hunks)} hunks for ambiguity check")
        
        for hunk in hunks:
            old_block = hunk.get('old_block', [])
            if not old_block:
                continue
                
            normalized_old_block = [normalize_line_for_comparison(line) for line in old_block]
            
            # Find all occurrences of this block
            occurrences = []
            for pos in range(len(normalized_file) - len(normalized_old_block) + 1):
                file_slice = normalized_file[pos:pos + len(normalized_old_block)]
                if file_slice == normalized_old_block:
                    occurrences.append(pos)
            
            logger.debug(f"Hunk #{hunk.get('number')}: Found {len(occurrences)} occurrences at positions {occurrences}")
            
            if len(occurrences) > 1:
                # Check if multiple occurrences are equally close to expected position
                expected_pos = hunk.get('old_start', 1) - 1
                closest_distance = min(abs(pos - expected_pos) for pos in occurrences)
                equally_close = [pos for pos in occurrences if abs(pos - expected_pos) == closest_distance]
                
                logger.debug(f"Expected position: {expected_pos}, closest distance: {closest_distance}, equally close: {equally_close}")
                
                # Reject if offset is very large (>100 lines) - too ambiguous
                if closest_distance > 100:
                    logger.error(f"Hunk #{hunk.get('number')}: Closest match is {closest_distance} lines away (>100). "
                               f"Too ambiguous to safely apply.")
                    for hunk_id in pipeline.result.hunks:
                        pipeline.update_hunk_status(
                            hunk_id=hunk_id,
                            stage=PipelineStage.SYSTEM_PATCH,
                            status=HunkStatus.FAILED,
                            error_details={
                                "error": "ambiguous_context",
                                "closest_distance": closest_distance,
                                "reason": "Closest match is >100 lines away - too ambiguous"
                            }
                        )
                    return False
                
                if len(equally_close) > 1:
                    logger.error(f"Hunk #{hunk.get('number')}: Context matches {len(equally_close)} locations equally "
                               f"at positions {equally_close}. Too ambiguous for system patch to safely apply.")
                    # Mark all hunks as failed due to ambiguity
                    for hunk_id in pipeline.result.hunks:
                        pipeline.update_hunk_status(
                            hunk_id=hunk_id,
                            stage=PipelineStage.SYSTEM_PATCH,
                            status=HunkStatus.FAILED,
                            error_details={
                                "error": "ambiguous_context",
                                "equally_close_matches": equally_close,
                                "reason": "Context matches multiple locations equally - cannot safely determine target"
                            }
                        )
                    return False
    
    # Backup the file before applying patch
    # If patch fails partway through, we need to restore the original
    backup_path = f"{file_path}.backup"
    try:
        shutil.copy2(file_path, backup_path)
    except Exception as e:
        logger.warning(f"Failed to create backup of {file_path}: {e}")
        backup_path = None
    
    # Calculate adaptive timeout based on diff size
    diff_lines = len(git_diff.splitlines())
    timeout = min(10, max(2, diff_lines / 100))  # 2-10 seconds
    
    patch_command = ['patch', '-p1', '--forward', '--no-backup-if-mismatch', '--reject-file=-', '--batch']
    if not has_indentation_changes:
        patch_command.append('--ignore-whitespace')
    patch_command.extend(['--verbose', '-i', '-'])
    
    try:
        with open(file_path, 'r', encoding='utf-8') as f:
            pre_patch_lines = f.read().splitlines()
        with preserved_line_endings(pipeline.file_path):
            patch_result = subprocess.run(
                patch_command,
                input=git_diff,
                encoding='utf-8',
                cwd=user_codebase_dir,
                capture_output=True,
                text=True,
                timeout=timeout
            )
        
        logger.debug(f"Patch stdout: {patch_result.stdout}")
        logger.debug(f"Patch stderr: {patch_result.stderr}")
        logger.debug(f"Patch return code: {patch_result.returncode}")
        
        # Check return code first
        if patch_result.returncode != 0:
            logger.warning(f"Patch command failed with return code {patch_result.returncode}")
            # Don't immediately fail - parse output to see if any hunks succeeded
        
        # Handle misordered hunks
        if "misordered hunks" in patch_result.stderr:
            logger.warning("Patch reported misordered hunks - marking all hunks as failed")
            # Restore backup since patch failed
            if backup_path and os.path.exists(backup_path):
                shutil.copy2(backup_path, file_path)
                os.remove(backup_path)
                logger.info(f"Restored original file from backup after patch failure")
            for hunk_id in pipeline.result.hunks:
                pipeline.update_hunk_status(
                    hunk_id=hunk_id,
                    stage=PipelineStage.SYSTEM_PATCH,
                    status=HunkStatus.FAILED,
                    error_details={"error": "misordered hunks"}
                )
            return False
        
        # Parse the patch output
        patch_status = parse_patch_output(patch_result.stdout, patch_result.stderr)
        
        # If parse_patch_output returns empty dict, it means general failure (malformed patch)
        if not patch_status and patch_result.returncode != 0:
            logger.error("Patch failed with no specific hunk status - marking all hunks as failed")
            # Restore backup since patch failed
            if backup_path and os.path.exists(backup_path):
                shutil.copy2(backup_path, file_path)
                os.remove(backup_path)
                logger.info(f"Restored original file from backup after patch failure")
            for hunk_id in pipeline.result.hunks:
                pipeline.update_hunk_status(
                    hunk_id=hunk_id,
                    stage=PipelineStage.SYSTEM_PATCH,
                    status=HunkStatus.FAILED,
                    error_details={"error": "patch_failed", "stderr": patch_result.stderr}
                )
            return False
        
        # A hunk applied "with fuzz" over a removal line deleted a file line
        # patch never compared with it (see patch_fuzz_guard).  The file is
        # put back and every hunk goes to the later stages, which match
        # removals by content.
        from ..application.patch_fuzz_guard import unverified_fuzz_removals
        unsafe_fuzz = unverified_fuzz_removals(git_diff, patch_status, pre_patch_lines)
        if unsafe_fuzz:
            logger.warning(
                f"Patch applied hunk(s) {unsafe_fuzz} with fuzz over a removal line that "
                f"does not match the file line it deleted - discarding the system patch result")
            if backup_path and os.path.exists(backup_path):
                shutil.copy2(backup_path, file_path)
                os.remove(backup_path)
                logger.info("Restored original file from backup after unverified fuzz")
            for hunk_id in pipeline.result.hunks:
                pipeline.update_hunk_status(
                    hunk_id=hunk_id,
                    stage=PipelineStage.SYSTEM_PATCH,
                    status=HunkStatus.FAILED,
                    error_details={"error": "fuzz_unverified_removal", "hunks": unsafe_fuzz}
                )
            return False

        # Update hunk statuses
        any_hunk_succeeded = False
        for hunk_id, status_info in patch_status.items():
            status_value = status_info.get("status")
            
            if status_value == "succeeded":
                any_hunk_succeeded = True
                # Get confidence from hunk data if available
                hunk_confidence = pipeline.result.hunks[hunk_id].hunk_data.get('correction_confidence', 1.0)
                pipeline.update_hunk_status(
                    hunk_id=hunk_id,
                    stage=PipelineStage.SYSTEM_PATCH,
                    status=HunkStatus.SUCCEEDED,
                    position=status_info.get("position"),
                    confidence=hunk_confidence
                )
            elif status_value == "already_applied":
                pipeline.update_hunk_status(
                    hunk_id=hunk_id,
                    stage=PipelineStage.SYSTEM_PATCH,
                    status=HunkStatus.ALREADY_APPLIED,
                    position=status_info.get("position")
                )
            else:
                pipeline.update_hunk_status(
                    hunk_id=hunk_id,
                    stage=PipelineStage.SYSTEM_PATCH,
                    status=HunkStatus.FAILED,
                    error_details={"error": status_info.get("error", "Unknown error")}
                )
        
        # Invalidate file cache after successful patch
        if any_hunk_succeeded:
            pipeline.invalidate_file_cache()
            # Clean up backup on success
            if backup_path and os.path.exists(backup_path):
                os.remove(backup_path)
        else:
            # Restore backup if no hunks succeeded
            if backup_path and os.path.exists(backup_path):
                shutil.copy2(backup_path, file_path)
                os.remove(backup_path)
                logger.info(f"Restored original file from backup - no hunks succeeded")
        
        return any_hunk_succeeded
        
    except subprocess.TimeoutExpired:
        logger.error(f"Patch command timed out after {timeout}s")
        # Restore backup on timeout
        if backup_path and os.path.exists(backup_path):
            shutil.copy2(backup_path, file_path)
            os.remove(backup_path)
            logger.info(f"Restored original file from backup after timeout")
        for hunk_id in pipeline.result.hunks:
            pipeline.update_hunk_status(
                hunk_id=hunk_id,
                stage=PipelineStage.SYSTEM_PATCH,
                status=HunkStatus.FAILED,
                error_details={"error": "timeout"}
            )
        return False
    except Exception as e:
        logger.error(f"Error applying patch: {str(e)}")
        # Restore and remove the backup so no <file>.backup is left behind
        if backup_path and os.path.exists(backup_path):
            shutil.copy2(backup_path, file_path)
            os.remove(backup_path)
        for hunk_id in pipeline.result.hunks:
            pipeline.update_hunk_status(
                hunk_id=hunk_id,
                stage=PipelineStage.SYSTEM_PATCH,
                status=HunkStatus.FAILED,
                error_details={"error": str(e)}
            )
        return False

def run_system_patch_stage(pipeline: DiffPipeline, user_codebase_dir: str, git_diff: str) -> bool:
    """
    Run the system patch stage of the pipeline.
    
    Args:
        pipeline: The diff pipeline
        user_codebase_dir: The base directory of the user's codebase
        git_diff: The git diff to apply
        
    Returns:
        True if any changes were written, False otherwise
    """
    logger.info("Starting system patch stage...")

    # GNU patch is not installed by default on Windows. Defer to git apply and
    # difflib instead of failing with FileNotFoundError on every apply.
    if shutil.which('patch') is None:
        logger.info("System 'patch' not found - deferring to git apply")
        for hunk_id in pipeline.result.hunks:
            pipeline.update_hunk_status(
                hunk_id=hunk_id,
                stage=PipelineStage.SYSTEM_PATCH,
                status=HunkStatus.PENDING
            )
        return False
    
    # Check for partial overlap before running system patch
    # This handles cases where diff was generated against older version of file
    # and some added lines already exist
    from ..validation.validators import detect_partial_overlap
    
    try:
        # Read the current file content
        with open(pipeline.file_path, 'r', encoding='utf-8') as f:
            file_lines = f.read().splitlines()
        
        # Parse hunks and check for partial overlap
        hunks = list(parse_unified_diff_exact_plus(git_diff, pipeline.file_path))
        for hunk in hunks:
            if detect_partial_overlap(file_lines, hunk):
                logger.info("Partial overlap detected - skipping system patch stage, deferring to difflib")
                # Mark all hunks as pending so they get processed by difflib
                for hunk_id in pipeline.result.hunks:
                    pipeline.update_hunk_status(
                        hunk_id=hunk_id,
                        stage=PipelineStage.SYSTEM_PATCH,
                        status=HunkStatus.PENDING
                    )
                return False
    except Exception as e:
        logger.debug(f"Error checking for partial overlap: {e}")
        # Continue with normal system patch if check fails
    
    # Check if diff contains indentation-only changes
    has_indentation_changes = _diff_has_indentation_changes(git_diff)
    if has_indentation_changes:
        logger.info("Detected indentation changes - will apply WITHOUT --ignore-whitespace")

    # OPTIMIZATION: Skip dry-run for small diffs to improve performance
    total_changes = len([l for l in git_diff.splitlines() if l.startswith(('+', '-')) and not l.startswith(('+++', '---'))])
    skip_dry_run = (
        total_changes < 100 and 
        not os.environ.get('ZIYA_FORCE_DRY_RUN') and
        len(pipeline.result.hunks) <= 5  # Also check hunk count
    )
    
    if skip_dry_run:
        logger.info(f"Skipping dry-run for small diff ({total_changes} changes, {len(pipeline.result.hunks)} hunks)")
        changes_written = apply_patch_directly(pipeline, user_codebase_dir, git_diff, has_indentation_changes)
        return changes_written

     # Log the exact input being passed to patch
    patch_cmd_dry = ['patch', '-p1', '--forward', '--no-backup-if-mismatch', '--reject-file=-', '--batch']
    if not has_indentation_changes:
        patch_cmd_dry.append('--ignore-whitespace')
    patch_cmd_dry.extend(['--verbose', '--dry-run', '-i', '-'])
    
    logger.debug(f"Running patch command (dry-run): {' '.join(patch_cmd_dry)}")
    logger.debug(f"Patch input string (repr):\n{repr(git_diff)}") # Log with repr to see hidden chars/newlines
    logger.debug("--- End Patch Input ---")
    
    # Do a dry run to see what we're up against
    try:
        # Calculate adaptive timeout based on diff size
        diff_lines = len(git_diff.splitlines())
        timeout = min(10, max(2, diff_lines / 100))  # 2-10 seconds
        
        logger.debug(f"Running patch command (dry-run): {' '.join(patch_cmd_dry)}")
        logger.debug(f"Patch input string (repr):\n{repr(git_diff)}") # Log with repr to see hidden chars/newlines
        logger.debug("--- End Patch Input ---")

        patch_result = subprocess.run(
            patch_cmd_dry,
            input=git_diff,
            encoding='utf-8',
            cwd=user_codebase_dir,
            capture_output=True,
            text=True,
            timeout=timeout
        )
        
        logger.debug(f"Patch dry run stdout: {patch_result.stdout}")
        logger.debug(f"Patch dry run stderr: {patch_result.stderr}")
        logger.debug(f"Patch dry run return code: {patch_result.returncode}")
        
        # Parse the dry run output
        dry_run_status = parse_patch_output(patch_result.stdout, patch_result.stderr)
        
        # OPTIMIZATION: Lazy verification - only verify when necessary
        needs_verification_count = sum(1 for s in dry_run_status.values() 
                                       if s.get("status") == "needs_verification")
        total_hunks = len(dry_run_status)
        
        if needs_verification_count > 0:
            # Scenario 1: All hunks need verification (likely all already applied)
            if needs_verification_count == total_hunks:
                logger.info(f"All {total_hunks} hunks need verification - performing detailed check")
                verify_hunks_with_file_content(pipeline, dry_run_status)
            
            # Scenario 2: Single hunk diff needs verification (high confidence needed)
            elif total_hunks == 1:
                logger.info("Single hunk needs verification - performing detailed check")
                verify_hunks_with_file_content(pipeline, dry_run_status)
            
            # Scenario 3: Small subset needs verification (< 30%)
            elif needs_verification_count < total_hunks * 0.3:
                logger.info(f"Only {needs_verification_count}/{total_hunks} hunks need verification - skipping and trying other methods")
                # Mark as failed to try other methods
                for hunk_id, status in dry_run_status.items():
                    if status.get("status") == "needs_verification":
                        dry_run_status[hunk_id]["status"] = "failed"
                        dry_run_status[hunk_id]["error"] = "Ambiguous patch result, trying alternative methods"
            
            # Scenario 4: Majority needs verification (verify all)
            else:
                logger.info(f"{needs_verification_count}/{total_hunks} hunks need verification - performing detailed check")
                verify_hunks_with_file_content(pipeline, dry_run_status)
        
        # Check if all changes are already applied
        # We need to check both stdout and stderr for errors
        has_malformed_error = "malformed patch" in patch_result.stderr
        has_failure = "failed" in patch_result.stdout.lower() or patch_result.returncode != 0
        
        already_applied = (
            "No file to patch" not in patch_result.stdout and 
            "Reversed (or previously applied)" in patch_result.stdout and
            not has_failure and
            not has_malformed_error and
            all(status.get("status") == "already_applied" for status in dry_run_status.values())
        )
        
        if already_applied:
            logger.info("All changes are already applied")
            for hunk_id in pipeline.result.hunks:
                pipeline.update_hunk_status(
                    hunk_id=hunk_id,
                    stage=PipelineStage.SYSTEM_PATCH,
                    status=HunkStatus.ALREADY_APPLIED
                )
            return False
        
        # Update hunk statuses based on dry run
        for hunk_id, status_info in dry_run_status.items():
            status_value = status_info.get("status")
            if status_value == "already_applied":
                pipeline.update_hunk_status(
                    hunk_id=hunk_id,
                    stage=PipelineStage.SYSTEM_PATCH,
                    status=HunkStatus.ALREADY_APPLIED,
                    position=status_info.get("position")
                )
            elif status_value == "succeeded":
                pipeline.update_hunk_status(
                    hunk_id=hunk_id,
                    stage=PipelineStage.SYSTEM_PATCH,
                    status=HunkStatus.PENDING  # Will be updated after actual patch
                )
            elif status_value == "needs_verification":
                # After verification, this should have been updated to either succeeded or already_applied
                # If it's still needs_verification, mark it as failed to try other methods
                pipeline.update_hunk_status(
                    hunk_id=hunk_id,
                    stage=PipelineStage.SYSTEM_PATCH,
                    status=HunkStatus.FAILED,
                    error_details={"error": "Verification needed but not completed"}
                )
            else:
                pipeline.update_hunk_status(
                    hunk_id=hunk_id,
                    stage=PipelineStage.SYSTEM_PATCH,
                    status=HunkStatus.FAILED,
                    error_details={"error": "Failed in dry run"}
                )
        
        # If no hunks succeeded in dry run, skip the actual patch
        if not any(status_info.get("status") == "succeeded" for status_info in dry_run_status.values()):
            logger.info("No hunks succeeded in dry run, skipping actual patch")
            return False
        
        # Apply the patch for real
        logger.info(f"Applying {sum(1 for v in dry_run_status.values() if v.get('status') == 'succeeded')}/{len(dry_run_status)} hunks with system patch...")
        patch_command_apply = ['patch', '-p1', '--forward', '--no-backup-if-mismatch', '--reject-file=-', '--batch', '--ignore-whitespace', '--verbose', '-i', '-']
        command_to_run_apply = patch_command_apply
        with preserved_line_endings(pipeline.file_path):
            patch_result = subprocess.run(
                command_to_run_apply,
                input=git_diff,
                encoding='utf-8',
                cwd=user_codebase_dir,
                capture_output=True,
                text=True,
                timeout=timeout  # Reuse the same adaptive timeout
            )
        
        logger.debug(f"Patch stdout: {patch_result.stdout}")
        logger.debug(f"Patch stderr: {patch_result.stderr}")
        logger.debug(f"Patch return code: {patch_result.returncode}")
        
        # Handle misordered hunks
        if "misordered hunks" in patch_result.stderr:
            logger.warning("Patch reported misordered hunks - marking all hunks as failed")
            for hunk_id in pipeline.result.hunks:
                pipeline.update_hunk_status(
                    hunk_id=hunk_id,
                    stage=PipelineStage.SYSTEM_PATCH,
                    status=HunkStatus.FAILED,
                    error_details={"error": "misordered hunks"}
                )
            return False
        
        # Parse the actual patch output
        patch_status = parse_patch_output(patch_result.stdout, patch_result.stderr)
        
        # Update hunk statuses based on actual patch
        all_hunks_succeeded = True
        any_hunk_succeeded = False
        
        # Calculate success rate for decision making
        successful_count = sum(1 for status in dry_run_status.values() if status.get("status") == "succeeded")
        total_count = len(dry_run_status)
        
        for hunk_id, status_info in patch_status.items():
            status_value = status_info.get("status")
            
            # Set any_hunk_succeeded early so all hunks benefit from this logic
            if status_info.get("status") == "succeeded":
                any_hunk_succeeded = True
            
            if status_info.get("status") == "succeeded":
                if patch_result.returncode == 0:
                    # Patch succeeded overall, mark as succeeded
                    pipeline.update_hunk_status(
                        hunk_id=hunk_id,
                        stage=PipelineStage.SYSTEM_PATCH,
                        status=HunkStatus.SUCCEEDED,
                        position=status_info.get("position"),
                        confidence=1.0 - (status_info.get("fuzz", 0) * 0.1)
                    )
                    logger.info(f"Marked hunk #{hunk_id} as SUCCEEDED in system patch")
                elif any_hunk_succeeded:
                    # At least one hunk succeeded, so this one likely applied too
                    pipeline.update_hunk_status(
                        hunk_id=hunk_id,
                        stage=PipelineStage.SYSTEM_PATCH,
                        status=HunkStatus.SUCCEEDED,
                        position=status_info.get("position"),
                        confidence=1.0 - (status_info.get("fuzz", 0) * 0.1)
                    )
                    logger.info(f"Marked hunk #{hunk_id} as SUCCEEDED (partial patch success)")
                else:
                    # This hunk matched but wasn't actually applied due to all-or-nothing behavior
                    pipeline.update_hunk_status(
                        hunk_id=hunk_id,
                        stage=PipelineStage.SYSTEM_PATCH,
                        status=HunkStatus.PENDING,  # Keep as PENDING so it's tried in later stages
                        position=status_info.get("position"),
                        confidence=1.0 - (status_info.get("fuzz", 0) * 0.1)
                    )
                    # Add a flag to indicate this hunk could have been applied separately
                    pipeline.result.hunks[hunk_id].hunk_data["could_apply_separately"] = True
                    logger.info(f"Hunk #{hunk_id} matched in system patch but kept as PENDING for later stages due to all-or-nothing behavior")
            elif status_info.get("status") == "already_applied":
                pipeline.update_hunk_status(
                    hunk_id=hunk_id,
                    stage=PipelineStage.SYSTEM_PATCH,
                    status=HunkStatus.ALREADY_APPLIED,
                    position=status_info.get("position")
                )
            else:  # failed
                error_details = {
                    "error": status_info.get("error", "application_failed"),
                    "details": status_info.get("details", "Failed to apply hunk")
                }
                pipeline.update_hunk_status(
                    hunk_id=hunk_id,
                    stage=PipelineStage.SYSTEM_PATCH,
                    status=HunkStatus.FAILED,
                    error_details=error_details
                )
                all_hunks_succeeded = False
        
        # Only mark changes as written if ALL hunks succeeded
        # System patch has all-or-nothing behavior - if any hunk fails, no changes are written
        # UPDATED: Also consider partial success when any hunks succeeded
        changes_written = any_hunk_succeeded and patch_result.returncode == 0
        
        # If any hunks succeeded, recognize that success
        if any_hunk_succeeded and not all_hunks_succeeded:
            logger.info(f"System patch applied {successful_count}/{total_count} hunks successfully")
            logger.info("Remaining hunks will be processed in later stages.")
        elif not any_hunk_succeeded:
            logger.warning("System patch failed to apply any hunks")
        
        pipeline.result.changes_written = changes_written
        return changes_written
        
    except subprocess.TimeoutExpired:
        logger.error("Patch command timed out")
        for hunk_id in pipeline.result.hunks:
            pipeline.update_hunk_status(
                hunk_id=hunk_id,
                stage=PipelineStage.SYSTEM_PATCH,
                status=HunkStatus.FAILED,
                error_details={"error": "timeout"}
            )
        return False
    except Exception as e:
        logger.error(f"Error in system patch stage: {str(e)}")
        for hunk_id in pipeline.result.hunks:
            pipeline.update_hunk_status(
                hunk_id=hunk_id,
                stage=PipelineStage.SYSTEM_PATCH,
                status=HunkStatus.FAILED,
                error_details={"error": str(e)}
            )
        return False

def mark_all_hunks_as_failed(pipeline: DiffPipeline, error_message: str, error_type: str = "application_failed") -> None:
    """
    Mark all hunks in the pipeline as failed with the given error message.
    
    Args:
        pipeline: The diff pipeline
        error_message: The error message to set
        error_type: The type of error that occurred
    """
    logger.info(f"Marking all hunks as failed: {error_message} (type: {error_type})")
    for hunk_id in pipeline.result.hunks:
        pipeline.update_hunk_status(
            hunk_id=hunk_id,
            stage=pipeline.current_stage,
            status=HunkStatus.FAILED,
            error_details={"error": error_type, "details": error_message}
        )

def run_git_apply_stage(pipeline: DiffPipeline, user_codebase_dir: str, git_diff: str) -> bool:
    """
    Run the git apply stage of the pipeline.
    
    Args:
        pipeline: The diff pipeline
        user_codebase_dir: The base directory of the user's codebase
        git_diff: The git diff to apply
        
    Returns:
        True if any changes were written, False otherwise
    """
    logger.info("Starting git apply stage...")
    
    if not git_diff.strip():
        logger.warning("Empty diff, skipping git apply stage")
        return False
    
    # Create a temporary file for the diff
    try:
        # Normalize the diff using whatthepatch before writing to file
        from ..application.git_diff import normalize_patch_with_whatthepatch, debug_patch_issues
        logger.info("Normalizing diff with whatthepatch before git apply")
        normalized_diff = normalize_patch_with_whatthepatch(git_diff)
        debug_patch_issues(normalized_diff)
        with tempfile.NamedTemporaryFile(mode='w', encoding='utf-8', suffix='.diff', delete=False) as temp_file:
            temp_file.write(normalized_diff)
            temp_path = temp_file.name
        
        # Do a dry run with git apply --check
        git_check_result = subprocess.run(
            ['git', 'apply', '--verbose', '--ignore-whitespace',
             '--ignore-space-change', '--whitespace=nowarn',
             '--check', temp_path],
            cwd=user_codebase_dir,
            capture_output=True,
            encoding='utf-8',
            errors='replace'
        )
        
        logger.debug(f"Git apply --check stdout: {git_check_result.stdout}")
        logger.debug(f"Git apply --check stderr: {git_check_result.stderr}")
        logger.debug(f"Git apply --check return code: {git_check_result.returncode}")
        
        # If check fails, mark all hunks as failed
        if git_check_result.returncode != 0:
            logger.warning("Git apply --check failed, marking all pending hunks as failed")
            for hunk_id, tracker in pipeline.result.hunks.items():
                if tracker.status == HunkStatus.PENDING:
                    pipeline.update_hunk_status(
                        hunk_id=hunk_id,
                        stage=PipelineStage.GIT_APPLY,
                        status=HunkStatus.FAILED,
                        error_details={"error": git_check_result.stderr}
                    )
            return False
        
        # Apply the diff with git apply
        with preserved_line_endings(pipeline.file_path):
            git_result = subprocess.run(
                ['git', 'apply', '--verbose', '--ignore-whitespace',
                 '--ignore-space-change', '--whitespace=nowarn',
                 '--reject', temp_path],
                cwd=user_codebase_dir,
                capture_output=True,
                encoding='utf-8',
                errors='replace'
            )
        
        logger.debug(f"Git apply stdout: {git_result.stdout}")
        logger.debug(f"Git apply stderr: {git_result.stderr}")
        logger.debug(f"Git apply return code: {git_result.returncode}")
        
        # Parse the git apply output to determine which hunks succeeded
        changes_written = False
        
        if git_result.returncode == 0:
            logger.info("Git apply succeeded")
            # Check if git apply reports clean application
            if "Applied patch" in git_result.stderr and "cleanly" in git_result.stderr:
                logger.info("Git apply reports clean application - marking all hunks as succeeded")
                # Mark all hunks as succeeded when git apply cleanly applies the entire patch
                for hunk_id, tracker in pipeline.result.hunks.items():
                    if tracker.status in (HunkStatus.PENDING, HunkStatus.FAILED):
                        pipeline.update_hunk_status(
                            hunk_id=hunk_id,
                            stage=PipelineStage.GIT_APPLY,
                            status=HunkStatus.SUCCEEDED
                        )
            else:
                # Only mark pending hunks as succeeded for partial success
                for hunk_id, tracker in pipeline.result.hunks.items():
                    if tracker.status == HunkStatus.PENDING:
                        pipeline.update_hunk_status(
                            hunk_id=hunk_id,
                            stage=PipelineStage.GIT_APPLY,
                            status=HunkStatus.SUCCEEDED
                        )
            changes_written = True
        elif "already applied" in git_result.stderr:
            logger.info("Some hunks were already applied")
            # Parse which hunks were already applied
            for hunk_id, tracker in pipeline.result.hunks.items():
                if tracker.status == HunkStatus.PENDING:
                    if str(hunk_id) in git_result.stderr and "already applied" in git_result.stderr:
                        pipeline.update_hunk_status(
                            hunk_id=hunk_id,
                            stage=PipelineStage.GIT_APPLY,
                            status=HunkStatus.ALREADY_APPLIED
                        )
                    else:
                        pipeline.update_hunk_status(
                            hunk_id=hunk_id,
                            stage=PipelineStage.GIT_APPLY,
                            status=HunkStatus.FAILED,
                            error_details={"error": "not applied"}
                        )
        else:
            logger.warning("Git apply failed")
            # Mark all pending hunks as failed
            for hunk_id, tracker in pipeline.result.hunks.items():
                if tracker.status == HunkStatus.PENDING:
                    pipeline.update_hunk_status(
                        hunk_id=hunk_id,
                        stage=PipelineStage.GIT_APPLY,
                        status=HunkStatus.FAILED,
                        error_details={"error": git_result.stderr}
                    )
        
        pipeline.result.changes_written = pipeline.result.changes_written or changes_written
        return changes_written
        
    except Exception as e:
        logger.error(f"Error in git apply stage: {str(e)}")
        for hunk_id, tracker in pipeline.result.hunks.items():
            if tracker.status == HunkStatus.PENDING:
                pipeline.update_hunk_status(
                    hunk_id=hunk_id,
                    stage=PipelineStage.GIT_APPLY,
                    status=HunkStatus.FAILED,
                    error_details={"error": str(e)}
                )
        return False
    finally:
        # Clean up the temporary file
        if 'temp_path' in locals() and os.path.exists(temp_path):
            os.unlink(temp_path)

def update_merged_hunk_status(pipeline, merged_hunk_mapping, new_hunk_index, status, stage, error_details=None, confidence=0.0):
    """
    Update the status of all original hunks that were merged into a single new hunk.
    
    Args:
        pipeline: The pipeline instance
        merged_hunk_mapping: Dictionary mapping new hunk indices to lists of original hunk indices
        new_hunk_index: Index of the new merged hunk (0-based)
        status: Status to set for all original hunks
        stage: Pipeline stage
        error_details: Optional error details
        confidence: Optional confidence score
    """
    if new_hunk_index in merged_hunk_mapping:
        original_indices = merged_hunk_mapping[new_hunk_index]
        logger.info(f"Updating status for merged hunk {new_hunk_index}: original hunks {original_indices} -> {status}")
        
        # Get the list of pending hunks to map indices to actual hunk IDs
        original_hunk_ids = sorted(pipeline.result.hunks.keys())
        pending_hunks = [hunk_id for hunk_id in original_hunk_ids 
                        if pipeline.result.hunks[hunk_id].status == HunkStatus.PENDING]
        
        for orig_idx in original_indices:
            if orig_idx < len(pending_hunks):
                hunk_id = pending_hunks[orig_idx]
                # Get confidence from hunk_data if not provided
                hunk_confidence = confidence if confidence > 0 else pipeline.result.hunks[hunk_id].hunk_data.get('correction_confidence', 0.0)
                pipeline.update_hunk_status(
                    hunk_id=hunk_id,
                    stage=stage,
                    status=status,
                    error_details=error_details,
                    confidence=hunk_confidence
                )
                logger.info(f"Updated original hunk #{hunk_id} (index {orig_idx}) to {status}")

def run_difflib_stage(pipeline: DiffPipeline, file_path: str, git_diff: str, original_lines: List[str], file_was_modified: bool = False) -> bool:
    """
    Run the difflib stage of the pipeline.
    
    Args:
        pipeline: The diff pipeline
        file_path: Path to the file to modify
        git_diff: The git diff to apply
        original_lines: The original file content as a list of lines
        file_was_modified: If True, previous stages modified the file, so hunks found should be marked as SUCCEEDED not ALREADY_APPLIED
        
    Returns:
        True if any changes were written, False otherwise
    """
    from ..core.config import get_context_size, get_search_radius, get_confidence_threshold
    
    # Set environment variables for difflib application if needed
    if os.environ.get('ZIYA_DIFF_CONTEXT_SIZE') is None:
        # Use a larger context size for difflib mode to improve matching
        os.environ['ZIYA_DIFF_CONTEXT_SIZE'] = str(get_context_size('large'))
    
    if os.environ.get('ZIYA_DIFF_SEARCH_RADIUS') is None:
        # Use a larger search radius for difflib mode to improve matching
        os.environ['ZIYA_DIFF_SEARCH_RADIUS'] = str(get_search_radius() * 2)
    
    logger.info("Starting difflib stage...")
    logger.info(f"File has {len(original_lines)} lines, file_was_modified={file_was_modified}")
    
    # Debug: check if QuestionProvider is in the file
    has_question_provider = any('QuestionProvider' in line for line in original_lines)
    logger.info(f"DEBUG: File contains QuestionProvider: {has_question_provider}")
    if has_question_provider:
        for i, line in enumerate(original_lines):
            if 'QuestionProvider' in line:
                logger.info(f"DEBUG: Found at line {i}: {repr(line[:70])}")
                if i < 5:  # Only show first few
                    break
    
    if not git_diff.strip():
        logger.warning("Empty diff, skipping difflib stage")
        return False
    
    # Store the original content for later comparison
    original_content = ''.join(original_lines)
    
    try:
        # Parse the hunks
        hunks = list(parse_unified_diff_exact_plus(git_diff, file_path))
        logger.info(f"Parsed {len(hunks)} hunks for difflib stage")
        
        # Handle miscounted hunk headers (LLM-generated diffs)
        # Check if new_count is significantly larger than what the header says
        if len(hunks) == 1:
            hunk = hunks[0]
            # A truncated/mangled hunk must never reach the full-file-replacement
            # heuristic below. The parser flagged 'malformed_header' (could not
            # reconcile the @@ counts with the body), could not auto-correct it
            # (header_corrected=False), and parsing yielded zero actual +/- lines
            # because a body line lost its ' '/'+'/'-' prefix upstream (e.g. a
            # context line split by an injected blank line, or a triple-backtick
            # rendered as '&#96;'). Its @@ header still spans most of the file, so
            # is_truncated_full_file below would rebuild the file from the few
            # surviving body lines and delete real code. Fail it loudly instead.
            # (Legitimate full-file replacements carry many '+' lines and never
            # match this zero-change signature, so they are unaffected.)
            from ..validation.validators import extract_diff_changes as _extract_dc
            _trunc_removed, _trunc_added = _extract_dc(hunk)
            if (hunk.get('malformed_header')
                    and not hunk.get('header_corrected', False)
                    and not _trunc_removed and not _trunc_added):
                _trunc_id = hunk.get('number', 1)
                logger.warning(
                    f"Hunk #{_trunc_id}: truncated/malformed (header declares a "
                    f"change but body parsed to zero +/- lines) - failing instead "
                    f"of treating it as a full-file replacement to avoid data loss."
                )
                pipeline.update_hunk_status(
                    hunk_id=_trunc_id,
                    stage=PipelineStage.DIFFLIB,
                    status=HunkStatus.FAILED,
                    error_details={"error": "truncated_malformed_hunk",
                                   "message": "Hunk body parsed to zero changes; unrecoverable"}
                )
                return False
            old_count = hunk.get('old_count', 0)
            new_count = hunk.get('new_count', 0)
            file_line_count = len(original_lines)
            
            # Count actual new lines in hunk
            lines = hunk.get('lines', [])
            actual_new_lines = sum(1 for line in lines if line.startswith(('+', ' ')))
            
            logger.info(f"Single hunk: old_count={old_count}, new_count={new_count}, actual_new={actual_new_lines}, file_lines={file_line_count}")
            
            # If actual new lines is much larger than new_count header (miscounted)
            # AND covers most of the file, treat as full replacement
            # But only if the discrepancy is significant (not just a few lines off)
            actual_old_lines = sum(1 for line in lines if line.startswith(('-', ' ')))
            # A whole-file header with a short body reads as a truncated
            # rewrite (the model stopped emitting the old side) and the file
            # is replaced by the body's new side.  Only when the surplus is
            # substantial: an 8-line header on a 6-line body (json_escape_
            # sequence) is a miscount, and treating it as a rewrite deleted
            # the two lines the body never mentioned.
            _missing_old = old_count - actual_old_lines
            is_truncated_full_file = (old_count >= file_line_count * 0.9
                                      and actual_old_lines < old_count * 0.8
                                      and _missing_old >= 5)
            is_miscounted_full_file = (actual_new_lines > new_count * 1.5
                                       and actual_new_lines > file_line_count
                                       and old_count >= file_line_count * 0.9)
            if is_miscounted_full_file or is_truncated_full_file:
                logger.info(f"Full file replacement: truncated={is_truncated_full_file}, miscounted={is_miscounted_full_file}")
                new_content_lines = []

                # The hunk body may not start at line 1 — find where its
                # first context/removal line appears in the original file
                # and preserve any preceding lines.
                first_old_line = None
                for bl in lines:
                    if bl.startswith((' ', '-')) and bl[1:].strip():
                        first_old_line = bl[1:].strip()
                        break
                pos = 0
                if first_old_line:
                    for idx, orig in enumerate(original_lines):
                        if orig.strip().rstrip('\n') == first_old_line:
                            if idx > 0:
                                new_content_lines.extend(
                                    line.rstrip('\n') for line in original_lines[:idx]
                                )
                            pos = idx
                            break

                # Walk the body against the file.  A context line is taken
                # from the FILE when it matches ignoring whitespace: the
                # diff's copy may carry the model's indentation, and context
                # must never rewrite what is there.  A removal consumes its
                # file line.  Lines after the body's reach are NOT kept: this
                # path exists for a header that spans the file, which says the
                # body's new side IS the file (markdown_renderer_language_cache
                # replaces an implementation whose tail the model never listed
                # as removed).  The miscount case that would make that
                # destructive is excluded above (``_missing_old``).
                def _same(a: str, b: str) -> bool:
                    return a.strip() == b.strip()

                for line in lines:
                    if line.startswith(' '):
                        if pos < len(original_lines) and _same(original_lines[pos], line[1:]):
                            new_content_lines.append(original_lines[pos].rstrip('\n'))
                            pos += 1
                        else:
                            new_content_lines.append(line[1:])
                    elif line.startswith('-'):
                        if pos < len(original_lines) and _same(original_lines[pos], line[1:]):
                            pos += 1
                    elif line.startswith('+'):
                        new_content_lines.append(line[1:])

                logger.info(f"Applying full file replacement: {len(new_content_lines)} lines")
                # Join with newlines
                new_content = '\n'.join(new_content_lines) + '\n' if not any('\n' in l for l in new_content_lines) else ''.join(new_content_lines)
                write_preserving_line_endings(file_path, new_content)
                # Say so: this path wrote the file but reported
                # changes_written=False, so callers saw "no changes needed"
                # for a file that had changed, and the language validation
                # (gated on changes_written) never looked at the result.
                pipeline.result.changes_written = True
                hunk_confidence = pipeline.result.hunks[1].hunk_data.get('correction_confidence', 1.0)
                pipeline.update_hunk_status(1, PipelineStage.DIFFLIB, HunkStatus.SUCCEEDED, confidence=hunk_confidence)
                pipeline.complete()
                return True
        
        # Fix overlapping hunks to prevent data corruption
        from ..application.overlapping_hunks_fix import fix_overlapping_hunks
        original_hunk_count = len(hunks)
        original_hunks = hunks.copy()  # Keep original hunks for reference
        
        # Pass the original file content to ensure correct old_block reconstruction
        original_file_content = ''.join(original_lines)
        hunks = fix_overlapping_hunks(hunks, original_file_content)
        
        # Track which original hunks were merged into which new hunks
        merged_hunk_mapping = {}  # new_hunk_index -> list of original hunk indices
        if len(hunks) != original_hunk_count:
            logger.info(f"Overlapping hunks fix: {original_hunk_count} -> {len(hunks)} hunks")
            
            # Build mapping from merged hunks back to original hunks
            for new_idx, hunk in enumerate(hunks):
                if 'merged_from' in hunk:
                    merged_hunk_mapping[new_idx] = hunk['merged_from']
                    logger.debug(f"Merged hunk {new_idx} contains original hunks: {hunk['merged_from']}")
                else:
                    # Find which original hunk this corresponds to
                    for orig_idx, orig_hunk in enumerate(original_hunks):
                        if (hunk['old_start'] == orig_hunk['old_start'] and 
                            hunk['old_count'] == orig_hunk['old_count']):
                            merged_hunk_mapping[new_idx] = [orig_idx]
                            break
        
        # Try to correct hunk line numbers if they appear to be wrong
        from ..application.hunk_line_correction import correct_hunk_line_numbers
        corrected_hunks, skipped_hunk_numbers = correct_hunk_line_numbers(hunks, original_lines)
        
        # Mark skipped hunks as failed
        for hunk_num in skipped_hunk_numbers:
            pipeline.update_hunk_status(
                hunk_id=hunk_num,
                stage=PipelineStage.DIFFLIB,
                status=HunkStatus.FAILED,
                error_details={"error": "Hunk skipped due to low confidence to prevent corruption"}
            )
            
        if corrected_hunks != hunks:
            logger.info("Applied hunk line number corrections")
            hunks = corrected_hunks
        
        # Check for malformed hunks first
        malformed_hunks = []
        for i, hunk in enumerate(hunks, 1):
            hunk_id = hunk.get('number', i)
            
            # Check if the hunk is malformed.  A count is optional in unified
            # diff ("@@ -63 +63 @@" means one line each side) and the parser
            # already defaulted it to 1; this check only rejects a header the
            # parser could not read.  The strict four-number form rejected the
            # single-line hunks the system prompt itself asks the model for.
            if 'header' in hunk and '@@ -' in hunk['header']:
                header_match = re.match(r'^@@ -(\d+)(?:,(\d+))? \+(\d+)(?:,(\d+))? @@', hunk['header'])
                if not header_match:
                    logger.warning(f"Malformed hunk header detected: {hunk['header']}")
                    malformed_hunks.append(hunk_id)
                    continue
            
            # Check if essential hunk data is missing
            # Note: old_block can be an empty list for empty files, so check for key existence
            if 'old_block' not in hunk or 'new_lines' not in hunk:
                logger.warning(f"Malformed hunk detected: missing old_block or new_lines keys")
                malformed_hunks.append(hunk_id)
                continue
            
            # Also check that new_lines is not None (empty list is OK for deletions)
            if hunk.get('new_lines') is None:
                logger.warning(f"Malformed hunk detected: new_lines is None")
                malformed_hunks.append(hunk_id)
                continue
        
        # If any hunks are malformed, mark them as failed and return
        if malformed_hunks:
            logger.warning(f"Found {len(malformed_hunks)} malformed hunks, marking as failed")
            for hunk_id in malformed_hunks:
                pipeline.update_hunk_status(
                    hunk_id=hunk_id,
                    stage=PipelineStage.DIFFLIB,
                    status=HunkStatus.FAILED,
                    error_details={"error": "Malformed hunk detected"}
                )
            return False
        
        # Check if all hunks are already applied        
        all_hunks_found_applied = False # Start as false, only set true if we actually find applied hunks
        any_hunks_processed = False # Track if we actually processed any hunks
        already_applied_hunks = []
        
        # Map hunk numbers to their IDs in the pipeline
        # After overlapping hunks fix, we need to account for merged hunks
        hunk_id_mapping = {}

        # Get the original hunk IDs in order
        original_hunk_ids = sorted(pipeline.result.hunks.keys())

        # Create a list of pending hunks (those that still need processing)
        pending_hunks = [hunk_id for hunk_id in original_hunk_ids 
                        if pipeline.result.hunks[hunk_id].status == HunkStatus.PENDING]

        # Log the pending hunks for debugging
        logger.info(f"Pending hunks that need processing: {pending_hunks}")

        # Create mapping from current sequential index to original hunk ID
        # This handles both normal hunks and merged hunks
        if merged_hunk_mapping:
            # We have merged hunks, so we need to create a more complex mapping
            logger.info(f"Creating hunk ID mapping with merged hunks: {merged_hunk_mapping}")
            
            for new_idx, original_indices in merged_hunk_mapping.items():
                # For merged hunks, we'll use the first original hunk's ID as the primary ID
                # but we need to mark all the original hunks as handled
                primary_original_idx = original_indices[0]
                if primary_original_idx < len(pending_hunks):
                    primary_hunk_id = pending_hunks[primary_original_idx]
                    hunk_id_mapping[new_idx + 1] = primary_hunk_id  # +1 because enumerate starts at 1
                    
                    # Mark all the merged original hunks as handled by this new hunk
                    for orig_idx in original_indices:
                        if orig_idx < len(pending_hunks):
                            orig_hunk_id = pending_hunks[orig_idx]
                            # We'll handle the status updates for merged hunks later
                            logger.debug(f"Original hunk {orig_hunk_id} (index {orig_idx}) merged into new hunk {new_idx + 1}")
                else:
                    # Fallback if we can't find the original hunk
                    hunk_id_mapping[new_idx + 1] = pending_hunks[0] if pending_hunks else new_idx + 1
        else:
            # No merged hunks, use the original logic
            if len(pending_hunks) == len(hunks):
                # If the number of pending hunks matches the number of hunks in the diff,
                # we can map them directly
                for i, hunk_id in enumerate(pending_hunks, 1):
                    hunk_id_mapping[i] = hunk_id
            else:
                # If there's a mismatch in the number of hunks, log a warning
                # and fall back to a best-effort mapping
                logger.warning(f"Mismatch between pending hunks ({len(pending_hunks)}) and hunks in diff ({len(hunks)})")
                
                # Try to match hunks by content if possible
                for i, hunk in enumerate(hunks, 1):
                    if i <= len(pending_hunks):
                        hunk_id_mapping[i] = pending_hunks[i-1]
                    else:
                        # If we run out of pending hunks, use a fallback
                        # Find the next available hunk ID
                        next_id = max(original_hunk_ids) + 1 if original_hunk_ids else i
                        hunk_id_mapping[i] = next_id
                        logger.warning(f"No pending hunk available for diff hunk #{i}, using ID {next_id}")

        # Log the mapping for debugging
        logger.info(f"Hunk ID mapping for discontiguous hunks: {hunk_id_mapping}")
        
        # Check each hunk
        hunk_id = None
        if hunks:  # Only set to True if we have hunks to process
            all_hunks_found_applied = True
        for i, hunk in enumerate(hunks, 1):
            
            # FIXED: Use the correct hunk ID from the mapping
            original_hunk_id = hunk_id_mapping.get(i)
            if original_hunk_id is None:
                logger.warning(f"No mapping found for hunk #{i}, using hunk number as fallback")
                original_hunk_id = hunk.get('number', i)
                
            # Log which hunk we're processing
            logger.info(f"Processing hunk #{i} (mapped to original hunk #{original_hunk_id})")
            
            # Skip hunks that are already marked as applied in the pipeline
            if original_hunk_id in pipeline.result.hunks and pipeline.result.hunks[original_hunk_id].status in (HunkStatus.SUCCEEDED, HunkStatus.ALREADY_APPLIED):
                logger.info(f"Skipping hunk #{original_hunk_id} as it's already been successfully applied")
                continue
                
            found_applied_at_any_pos = False
            
            # Merged hunks contain combined content from multiple original hunks and
            # won't match the current file state as-is. Instead, check each constituent
            # original hunk independently - if ALL constituents are already applied in
            # the file, the merged hunk is effectively already applied and re-applying
            # it on a second pass would corrupt the file.
            is_merged_hunk = merged_hunk_mapping and (i-1) in merged_hunk_mapping
            if is_merged_hunk:
                constituent_indices = merged_hunk_mapping[i-1]
                all_constituents_applied = True
                for orig_idx in constituent_indices:
                    if orig_idx >= len(original_hunks):
                        all_constituents_applied = False
                        break
                    orig_hunk = original_hunks[orig_idx]
                    orig_applied = False
                    # Search a window around the original hunk's expected position.
                    exp = max(0, orig_hunk.get('old_start', 1) - 1)
                    search_radius = 50
                    from ..validation.validators import detect_malformed_state
                    _orig_malformed = detect_malformed_state(original_lines, orig_hunk)
                    for p in range(max(0, exp - search_radius),
                                   min(len(original_lines), exp + search_radius) + 1):
                        if is_hunk_already_applied(original_lines, orig_hunk, p, ignore_whitespace=True, _malformed=_orig_malformed):
                            orig_applied = True
                            break
                    if not orig_applied:
                        all_constituents_applied = False
                        break
                if all_constituents_applied:
                    logger.info(
                        f"Merged hunk #{i}: all {len(constituent_indices)} constituent hunks "
                        f"already applied - marking as already applied"
                    )
                    found_applied_at_any_pos = True
                    any_hunks_processed = True
                    update_merged_hunk_status(pipeline, merged_hunk_mapping, i-1,
                                              HunkStatus.ALREADY_APPLIED, PipelineStage.DIFFLIB)
                    continue
                else:
                    logger.info(f"Merged hunk #{i}: constituents not all applied - will apply directly")
                    all_hunks_found_applied = False
                    continue
            
            # Check if this specific hunk is already applied anywhere in the file
            # OPTIMIZATION: Use smarter search instead of checking every position
            search_positions = []
            
            # Strategy 1: Check around the expected position first (most likely)
            expected_line = hunk.get('old_start_line', 1) - 1  # Convert to 0-based
            search_radius = 50  # Check within 50 lines of expected position
            start_search = max(0, expected_line - search_radius)
            end_search = min(len(original_lines), expected_line + search_radius)
            search_positions.extend(range(start_search, end_search + 1))
            
            # Strategy 2: If hunk has distinctive content, search for that first
            if 'new_lines' in hunk and hunk.get('new_lines'):
                # Look for the first distinctive line to narrow down search
                distinctive_line = None
                for line in hunk['new_lines']:
                    stripped = line.strip()
                    if len(stripped) > 10 and not stripped.startswith(('if ', 'for ', 'while ', 'def ', 'class ')):
                        distinctive_line = stripped
                        break
                
                if distinctive_line:
                    # Find positions where this distinctive line appears
                    # NOTE: use a non-'i' loop variable here; the outer loop
                    # `for i, hunk in enumerate(hunks, 1)` relies on `i` being
                    # the hunk index for hunk_id_mapping lookups after this block.
                    for file_idx, file_line in enumerate(original_lines):
                        if file_line.strip() == distinctive_line:
                            # Add positions around this match
                            for offset in range(-5, 6):  # Check 5 lines before/after
                                pos = file_idx + offset
                                if 0 <= pos <= len(original_lines) and pos not in search_positions:
                                    search_positions.append(pos)
            
            # Strategy 3: Only do full file search as last resort and with sampling
            if not search_positions:
                # Sample every 10th position instead of checking every position
                sample_step = max(1, len(original_lines) // 100)
                search_positions = list(range(0, len(original_lines) + 1, sample_step))
            
            # Remove duplicates and sort
            search_positions = sorted(set(search_positions))
            logger.debug(f"Optimized already-applied check: searching {len(search_positions)} positions instead of {len(original_lines) + 1}")
            
            # Hoist invariants out of the position loop.
            from ..validation.validators import detect_malformed_state, extract_diff_changes, _validate_removal_content
            _malformed = detect_malformed_state(original_lines, hunk)
            _file_content_normalized = "\n".join(
                normalize_line_for_comparison(line) for line in original_lines
            )

            for pos in search_positions:
                # First check if the target state (new_lines) is already present in the file
                # This is the most important check - if the target state is already there, we can mark it as already applied
                if 'new_lines' in hunk and pos + len(hunk.get('new_lines', [])) <= len(original_lines):
                    # Extract the expected content after applying the hunk
                    new_lines = hunk.get('new_lines', [])
                    file_slice = original_lines[pos:pos+len(new_lines)]
                    
                    # Normalize both for comparison
                    normalized_file_slice = [normalize_line_for_comparison(line) for line in file_slice]
                    normalized_new_lines = [normalize_line_for_comparison(line) for line in new_lines]
                    
                    # If the file already contains the target state, mark it as already applied
                    if normalized_file_slice == normalized_new_lines:
                        # For deletion hunks, we need to check if the content to be deleted
                        # still exists in the file. If it does, the hunk is NOT already applied.
                        if 'removed_lines' in hunk:
                            removed_lines = hunk.get('removed_lines', [])
                            
                            # If this is a deletion hunk (has lines to remove)
                            if removed_lines:
                                # Check if the content to be deleted still exists anywhere in the file
                                removed_content = "\n".join([normalize_line_for_comparison(line) for line in removed_lines])
                                # If the content to be deleted still exists in the file,
                                # then the hunk is NOT already applied
                                if removed_content in _file_content_normalized:
                                    logger.debug(f"Deletion hunk not applied - content to be deleted still exists in file at pos {pos}")
                                    continue
                        
                        # Also check if the old_block matches what's in the file
                        # This prevents marking a hunk as "already applied" when the file has content
                        # that doesn't match what we're trying to remove
                        if 'old_block' in hunk:
                            # Extract the lines we're trying to remove
                            removed_lines = []
                            for line in hunk.get('old_block', []):
                                if line.startswith('-'):
                                    removed_lines.append(line[1:])
                            
                            # If there are lines to remove, check if they match the file content
                            if removed_lines:
                                # Check if we have enough lines in the file to compare
                                if pos + len(removed_lines) <= len(original_lines):
                                    # Compare the file content with the lines we're trying to remove
                                    file_slice_for_removed = original_lines[pos:pos+len(removed_lines)]
                                    
                                    # Normalize both for comparison
                                    normalized_file_slice_for_removed = [normalize_line_for_comparison(line) for line in file_slice_for_removed]
                                    normalized_removed_lines = [normalize_line_for_comparison(line) for line in removed_lines]
                                    
                                    # If the file content doesn't match what we're trying to remove,
                                    # then this hunk can't be already applied here
                                    if normalized_file_slice_for_removed != normalized_removed_lines:
                                        # Skip this position - the content doesn't match what we're trying to remove
                                        logger.debug(f"Skipping position {pos} - file content doesn't match what we're trying to remove")
                                        continue
                        
                        # For pure additions (like import statements), check if the exact content exists
                        # in the file before marking as already applied
                        if 'old_block' in hunk:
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
                                if added_content not in _file_content_normalized:
                                    logger.debug(f"Pure addition not found in file content")
                                    continue
                        
                        # CRITICAL: Check for malformed state before marking as already applied
                        if _malformed:
                            logger.info(f"Hunk #{i} (original ID #{original_hunk_id}) detected in malformed state - not marking as already applied")
                            all_hunks_found_applied = False
                            continue
                        
                        # ADDITIONAL CHECK: For hunks with removals, ensure removal content actually exists
                        removed_lines, _ = extract_diff_changes(hunk)
                        if removed_lines and not _validate_removal_content(original_lines, removed_lines, pos):
                            logger.info(f"Hunk #{i} (original ID #{original_hunk_id}) removal validation failed - not marking as already applied")
                            all_hunks_found_applied = False
                            continue
                        
                        found_applied_at_any_pos = True
                        # Use the correct hunk ID from the mapping
                        pipeline_hunk_id = hunk_id_mapping.get(i, original_hunk_id)
                        
                        # CRITICAL: If file was modified by previous stages, mark as SUCCEEDED not ALREADY_APPLIED
                        if file_was_modified:
                            # Hunk was applied by a previous stage (system_patch or git_apply)
                            if merged_hunk_mapping and (i-1) in merged_hunk_mapping:
                                update_merged_hunk_status(pipeline, merged_hunk_mapping, i-1, HunkStatus.SUCCEEDED, PipelineStage.DIFFLIB)
                            else:
                                hunk_confidence = pipeline.result.hunks[pipeline_hunk_id].hunk_data.get('correction_confidence', 0.0)
                                pipeline.update_hunk_status(
                                    hunk_id=pipeline_hunk_id,
                                    stage=PipelineStage.DIFFLIB,
                                    status=HunkStatus.SUCCEEDED,
                                    confidence=hunk_confidence
                                )
                            logger.info(f"Hunk #{i} (original ID #{pipeline_hunk_id}) was applied by previous stage")
                        else:
                            # Hunk was already in the file before we started
                            already_applied_hunks.append(pipeline_hunk_id)
                            if merged_hunk_mapping and (i-1) in merged_hunk_mapping:
                                update_merged_hunk_status(pipeline, merged_hunk_mapping, i-1, HunkStatus.ALREADY_APPLIED, PipelineStage.DIFFLIB)
                            else:
                                pipeline.update_hunk_status(
                                    hunk_id=pipeline_hunk_id,
                                    stage=PipelineStage.DIFFLIB,
                                    status=HunkStatus.ALREADY_APPLIED
                                )
                            logger.info(f"Hunk #{i} (original ID #{pipeline_hunk_id}) was already in file")
                        
                        logger.info(f"Hunk #{i} (original ID #{pipeline_hunk_id}) is already applied at position {pos}")
                        break
                
                # If we haven't found it already applied, use the standard check
                if not found_applied_at_any_pos and is_hunk_already_applied(original_lines, hunk, pos, ignore_whitespace=False, _malformed=_malformed):
                    if _malformed:
                        logger.info(f"Hunk #{i} (original ID #{original_hunk_id}) detected in malformed state - not marking as already applied")
                        all_hunks_found_applied = False
                        continue
                    
                    # ADDITIONAL CHECK: For hunks with removals, ensure removal content actually exists
                    removed_lines, _ = extract_diff_changes(hunk)
                    if removed_lines and not _validate_removal_content(original_lines, removed_lines, pos):
                        logger.info(f"Hunk #{i} (original ID #{original_hunk_id}) removal validation failed - not marking as already applied")
                        all_hunks_found_applied = False
                        continue
                    
                    found_applied_at_any_pos = True
                    # Use the correct hunk ID from the mapping
                    pipeline_hunk_id = hunk_id_mapping.get(i, original_hunk_id)
                    already_applied_hunks.append(pipeline_hunk_id)
                    
                    # Update the hunk status in the pipeline
                    # Check if this is a merged hunk and update all original hunks
                    if merged_hunk_mapping and (i-1) in merged_hunk_mapping:
                        update_merged_hunk_status(pipeline, merged_hunk_mapping, i-1, HunkStatus.ALREADY_APPLIED, PipelineStage.DIFFLIB)
                    else:
                        pipeline.update_hunk_status(
                            hunk_id=pipeline_hunk_id,
                            stage=PipelineStage.DIFFLIB,
                            status=HunkStatus.ALREADY_APPLIED
                        )
                    logger.info(f"Hunk #{i} (original ID #{pipeline_hunk_id}) is already applied at position {pos}")
                    break
            
            # Fallback: If not found in local search AND local search was very limited, try full file search
            # Only do this if we had very few search positions (< 100), indicating line numbers are way off
            if not found_applied_at_any_pos and len(search_positions) < 100 and 'new_lines' in hunk:
                new_lines = hunk.get('new_lines', [])
                old_block = hunk.get('old_block', [])
                
                # Skip full file search for large deletions (>10 lines deleted)
                # The context lines might match elsewhere, causing false "already applied" detection
                if old_block and len(old_block) > len(new_lines) + 10:
                    logger.info(f"Skipping full file search for large deletion hunk #{i} (deletes {len(old_block) - len(new_lines)} lines)")
                    all_hunks_found_applied = False
                    continue
                
                logger.info(f"Local already-applied search failed for hunk #{i} with limited search space, trying full file search")
                normalized_new_lines = [normalize_line_for_comparison(line) for line in new_lines]
                normalized_old_block = [normalize_line_for_comparison(line) for line in old_block]
                
                for pos in range(len(original_lines) - len(new_lines) + 1):
                    file_slice = original_lines[pos:pos+len(new_lines)]
                    normalized_file_slice = [normalize_line_for_comparison(line) for line in file_slice]
                    
                    # Check if new_lines matches
                    if normalized_file_slice == normalized_new_lines:
                        # For deletions/modifications, also verify old_block doesn't exist
                        # If old_block still exists, the change hasn't been applied yet
                        if old_block and old_block != new_lines:
                            # Check if old_block exists anywhere in the file
                            old_block_exists = False
                            # For "re-add" patterns (e.g. diffs with `\ No newline at end
                            # of file` that remove and re-add the last line before
                            # appending more content), old_block is a strict prefix/subset
                            # of new_lines and will always "exist" inside the
                            # already-applied new_lines region. In that case, matching
                            # inside the new_lines region is not evidence that the hunk
                            # is un-applied - so exclude it. Only apply this exclusion
                            # when old_block is genuinely shorter than new_lines; when
                            # they are the same length (e.g. indentation-only changes
                            # where normalize(old)==normalize(new)), the matched region
                            # is the only place the old content can live, and excluding
                            # it would incorrectly report "already applied".
                            exclude_new_region = len(old_block) < len(new_lines)
                            new_region_start = pos
                            new_region_end = pos + len(new_lines)
                            for check_pos in range(len(original_lines) - len(old_block) + 1):
                                if exclude_new_region and new_region_start <= check_pos < new_region_end:
                                    continue
                                check_slice = original_lines[check_pos:check_pos+len(old_block)]
                                normalized_check = [normalize_line_for_comparison(line) for line in check_slice]
                                if normalized_check == normalized_old_block:
                                    old_block_exists = True
                                    break
                            
                            # If old content still exists, change is NOT applied
                            if old_block_exists:
                                logger.info(f"Position {pos} has new content but old content still exists - not applied")
                                continue
                        
                        found_applied_at_any_pos = True
                        pipeline_hunk_id = hunk_id_mapping.get(i, hunk.get('number', i))
                        
                        # CRITICAL: If a previous stage (system_patch / git_apply) already
                        # wrote this hunk's change, the full-file search now finds the hunk's
                        # new_lines present in the MODIFIED file. That is a SUCCESS by an
                        # earlier stage, not an "already applied" no-op against the original.
                        # Marking it ALREADY_APPLIED here adds it to skip_hunks and drops it
                        # from the change set — which, in a multi-hunk diff over identical
                        # adjacent blocks, silently loses the edit. Mirror the file_was_modified
                        # guard the distinctive-block branch above already uses.
                        if file_was_modified:
                            if merged_hunk_mapping and (i-1) in merged_hunk_mapping:
                                update_merged_hunk_status(pipeline, merged_hunk_mapping, i-1, HunkStatus.SUCCEEDED, PipelineStage.DIFFLIB)
                            else:
                                hunk_confidence = pipeline.result.hunks[pipeline_hunk_id].hunk_data.get('correction_confidence', 0.0)
                                pipeline.update_hunk_status(
                                    hunk_id=pipeline_hunk_id,
                                    stage=PipelineStage.DIFFLIB,
                                    status=HunkStatus.SUCCEEDED,
                                    confidence=hunk_confidence
                                )
                            logger.info(f"Hunk #{i} (original ID #{pipeline_hunk_id}) was applied by a previous stage (found via full file search)")
                        else:
                            already_applied_hunks.append(pipeline_hunk_id)
                            if merged_hunk_mapping and (i-1) in merged_hunk_mapping:
                                update_merged_hunk_status(pipeline, merged_hunk_mapping, i-1, HunkStatus.ALREADY_APPLIED, PipelineStage.DIFFLIB)
                            else:
                                pipeline.update_hunk_status(
                                    hunk_id=pipeline_hunk_id,
                                    stage=PipelineStage.DIFFLIB,
                                    status=HunkStatus.ALREADY_APPLIED
                                )
                            logger.info(f"Hunk #{i} (original ID #{pipeline_hunk_id}) is already applied at position {pos} (found via full file search)")
                        break
            
            if not found_applied_at_any_pos:
                logger.info(f"Hunk #{i} (original ID #{original_hunk_id}) is not already applied")
                any_hunks_processed = True
                all_hunks_found_applied = False
            else:
                any_hunks_processed = True
                
        # Only consider all hunks applied if we actually processed some hunks and found them all applied
        if not any_hunks_processed:
            all_hunks_found_applied = False
            logger.info("No hunks were processed (likely all skipped), not marking as already applied")
                
        # Special handling for misordered hunks and multi-hunk same function cases
        from ..application.hunk_ordering import is_misordered_hunks_case, is_multi_hunk_same_function_case
        if is_misordered_hunks_case(hunks):
            logger.info("Detected misordered hunks case, will use special handling")
        elif is_multi_hunk_same_function_case(hunks):
            logger.info("Detected multi-hunk same function case, will use special handling")
        
        if all_hunks_found_applied:
            logger.info("All hunks already applied, returning original content")
            # Mark all pending hunks as already applied (but don't override failed hunks)
            for hunk_id, tracker in pipeline.result.hunks.items():
                if tracker.status == HunkStatus.PENDING:
                    # Clear any previous error details since the hunk is actually already applied
                    pipeline.update_hunk_status(
                        hunk_id=hunk_id,
                        stage=PipelineStage.DIFFLIB,
                        status=HunkStatus.ALREADY_APPLIED,
                        error_details=None  # Clear previous errors
                    )
                    logger.info(f"Marked hunk #{hunk_id} as ALREADY_APPLIED (ignoring previous errors)")
                elif tracker.status == HunkStatus.FAILED:
                    logger.info(f"Hunk #{hunk_id} remains FAILED (not overriding with already applied)")
            
            # Explicitly add all hunks to already_applied_hunks (except failed ones)
            for i, hunk in enumerate(hunks, 1):
                # FIXED: Use the correct hunk ID from the mapping
                pipeline_hunk_id = hunk_id_mapping.get(i, hunk.get('number', i))
                tracker = pipeline.result.hunks.get(pipeline_hunk_id)
                if tracker and tracker.status != HunkStatus.FAILED and pipeline_hunk_id not in pipeline.result.already_applied_hunks:
                    pipeline.result.already_applied_hunks.append(pipeline_hunk_id)
            
            # Set the status to success for already applied hunks
            pipeline.result.status = "success"
            pipeline.result.changes_written = False
            
            # Complete the pipeline and return success
            pipeline.complete()
            
            # No need to modify the result_dict - the to_dict method will properly
            # include the already_applied_hunks from the pipeline result
            
            return False
        
        # Filter out hunks that are already marked as applied or succeeded
        hunks_to_apply = []
        hunks_to_skip = []
        
        # Two numberings are in play.  ``hunk_id`` is the hunk's id in the
        # pipeline (its position in the diff as submitted).  The appliers
        # below read ``git_diff`` -- only the hunks earlier stages left over --
        # and know each hunk by its number in THAT diff.  The skip list is
        # read by the appliers, so it holds their numbers.  Holding pipeline
        # ids, a skip of pipeline hunk 5 matched nothing in a two-hunk
        # remainder, and a hunk already in the file was applied a second time.
        for i, hunk in enumerate(hunks, 1):
            hunk_id = hunk_id_mapping.get(i, hunk.get('number', i))
            if hunk_id in pipeline.result.hunks:
                tracker = pipeline.result.hunks[hunk_id]
                if tracker.status in (HunkStatus.ALREADY_APPLIED, HunkStatus.SUCCEEDED):
                    logger.info(f"Skipping hunk #{i} (ID #{hunk_id}) - status is {tracker.status.value}")
                    hunks_to_skip.append(hunk.get('number', i))
                else:
                    hunks_to_apply.append(hunk)
            else:
                hunks_to_apply.append(hunk)
        
        if not hunks_to_apply:
            logger.info("All hunks are already applied or succeeded, no need to apply diff")
            return False
        
        # Apply the diff with difflib
        try:
            # CRITICAL: Check for malformed hunks before application
            from ..validation.validators import detect_malformed_state
            malformed_hunks = []
            for i, hunk in enumerate(hunks, 1):
                if detect_malformed_state(original_lines, hunk):
                    # Skip list: the applier's number.  Status: the pipeline's id.
                    hunk_id = hunk.get('number', i)
                    malformed_hunks.append(hunk_id)
                    logger.info(f"Hunk #{hunk_id} detected as malformed - marking as failed")
                    pipeline.update_hunk_status(
                        hunk_id=hunk_id_mapping.get(i, hunk_id),
                        stage=PipelineStage.DIFFLIB,
                        status=HunkStatus.FAILED,
                        error_details={"error": "Malformed state detected - both old and new content exist"}
                    )
            
            # Add malformed hunks to the skip list
            if malformed_hunks:
                logger.info(f"Adding malformed hunks to skip list: {malformed_hunks}")
                hunks_to_skip.extend(malformed_hunks)
            
            # If all hunks are malformed, return failure
            if len(malformed_hunks) == len(hunks):
                logger.warning("All hunks are malformed, cannot apply diff")
                return False
            
            # First try with the hybrid forced mode
            try:
                logger.info("Attempting to apply diff with hybrid forced mode")
                
                # Use the merged hunks directly instead of re-parsing the original diff
                if merged_hunk_mapping:
                    logger.info("Using merged hunks for difflib application")
                    modified_lines = apply_diff_with_difflib_hybrid_forced_hunks(
                        file_path, 
                        hunks,  # Use the merged hunks directly
                        original_lines,
                        skip_hunks=hunks_to_skip
                    )
                else:
                    logger.info("Using original diff content for difflib application")
                    # Pass the list of hunks to skip to the hybrid forced mode
                    modified_lines = apply_diff_with_difflib_hybrid_forced(
                        file_path, 
                        git_diff, 
                        original_lines,
                        skip_hunks=hunks_to_skip
                    )
                modified_content = ''.join(modified_lines)
                logger.info(f"Modified content has {len(modified_lines)} lines")
                
                # CRITICAL VERIFICATION: Check if the content actually changed
                if modified_content == original_content:
                    logger.warning("Hybrid forced mode claimed success but no changes were made to the content")
                    # This could be a case where the changes were already applied
                    # Double-check if hunks are already applied
                    all_already_applied = True
                    for i, hunk in enumerate(hunks, 1):
                        hunk_applied = False
                        hunk_id = hunk.get('number', i)
                        # Check if this hunk is already applied anywhere in the file
                        from ..validation.validators import detect_malformed_state, extract_diff_changes, _validate_removal_content
                        _malformed = detect_malformed_state(original_lines, hunk)
                        for pos in range(len(original_lines) + 1):
                            if _malformed:
                                hunk_applied = False
                                break
                            
                            # ADDITIONAL CHECK: For hunks with removals, ensure removal content actually exists
                            removed_lines, _ = extract_diff_changes(hunk)
                            if removed_lines and not _validate_removal_content(original_lines, removed_lines, pos):
                                logger.info(f"Hunk #{hunk_id} removal validation failed - not marking as already applied")
                                hunk_applied = False
                                break
                            
                            if is_hunk_already_applied(original_lines, hunk, pos, _malformed=_malformed):
                                hunk_applied = True
                                logger.info(f"Verified hunk #{hunk_id} is already applied at position {pos}")
                                break
                        if not hunk_applied:
                            all_already_applied = False
                            break
                    
                    if all_already_applied:
                        # All hunks were actually already applied
                        logger.info("Verified all hunks were already applied")
                        for hunk_id, tracker in pipeline.result.hunks.items():
                            if tracker.status == HunkStatus.PENDING:
                                pipeline.update_hunk_status(
                                    hunk_id=hunk_id,
                                    stage=PipelineStage.DIFFLIB,
                                    status=HunkStatus.ALREADY_APPLIED
                                )
                                logger.info(f"Marked hunk #{hunk_id} as ALREADY_APPLIED")
                        # Set changes_written to False since no actual changes were made
                        pipeline.result.changes_written = False
                        return False
                    else:
                        # Hunks were not applied and no changes were made
                        logger.warning("Hunks were not already applied but no changes were made")
                        for hunk_id, tracker in pipeline.result.hunks.items():
                            if tracker.status == HunkStatus.PENDING:
                                pipeline.update_hunk_status(
                                    hunk_id=hunk_id,
                                    stage=PipelineStage.DIFFLIB,
                                    status=HunkStatus.FAILED,
                                    error_details={"error": "No changes were applied despite success claim"}
                                )
                                logger.info(f"Marked hunk #{hunk_id} as FAILED due to no actual changes")
                        # Set changes_written to False since no actual changes were made
                        pipeline.result.changes_written = False
                        return False
                
                logger.info("Successfully applied diff with hybrid forced mode - verified content changes")

                # Write the modified content back to the file
                logger.info(f"About to write {len(modified_content)} chars to file")
                logger.info(f"First 200 chars of modified_content: {repr(modified_content[:200])}")
                
                # DEBUG: Check line 23
                lines = modified_content.splitlines(True)
                if len(lines) > 22:
                    logger.info(f"DEBUG: Line 23 before write: {repr(lines[22])}")
                
                # Detect and remove duplicated content
                # Sometimes fuzzy matching creates duplicates when it can't distinguish locations
                modified_lines = modified_content.splitlines(keepends=True)
                original_line_count = len(original_lines)
                
                # Check if content appears to be duplicated (file is roughly 2x original size)
                # Skip if original file was empty (original_line_count == 0)
                if len(modified_lines) >= original_line_count * 1.8 and original_line_count > 0:
                    # Look for the original content appearing twice
                    # Compare first N lines with lines starting at various offsets
                    for offset in range(original_line_count - 2, original_line_count + 3):
                        if offset <= 0 or offset >= len(modified_lines):
                            continue
                        
                        # Check if original content appears at this offset
                        matches = 0
                        for i, orig_line in enumerate(original_lines):
                            if offset + i >= len(modified_lines):
                                break
                            if orig_line.strip() == modified_lines[offset + i].strip():
                                matches += 1
                        
                        # If most lines match, we found a duplicate
                        if matches >= len(original_lines) * 0.7:
                            logger.warning(f"Detected duplicated content at offset {offset}")
                            logger.warning(f"Original: {len(original_lines)} lines, Modified: {len(modified_lines)} lines, Matches: {matches}")
                            # Keep only content from offset onwards (the version with changes)
                            modified_content = ''.join(modified_lines[offset:])
                            logger.info(f"Removed duplicate, keeping {len(modified_lines) - offset} lines")
                            break
                
                write_preserving_line_endings(file_path, modified_content)
                logger.info(f"Successfully wrote changes to {file_path}")
                
                pipeline.result.changes_written = True
                
                # Only update hunks that were actually processed by difflib
                # Don't override hunks that were already handled in earlier stages
                for hunk_id, tracker in pipeline.result.hunks.items():
                    if tracker.status == HunkStatus.PENDING:
                        pipeline.update_hunk_status(
                            hunk_id=hunk_id,
                            stage=PipelineStage.DIFFLIB,
                            status=HunkStatus.SUCCEEDED
                        )
                        logger.info(f"Marked hunk #{hunk_id} as SUCCEEDED in difflib stage")
                    else:
                        logger.info(f"Skipping hunk #{hunk_id} - already has status {tracker.status.value} from {tracker.current_stage.value}")
                
                return True
                
            except Exception as e:
                # Check if this is a partial success case
                # PatchApplicationError keeps its payload in .details and passes
                # only the message to Exception, so e.args never holds it.
                error_details = getattr(e, 'details', None)
                if not isinstance(error_details, dict):
                    error_details = e.args[1] if len(e.args) > 1 and isinstance(e.args[1], dict) else {}
                
                if hasattr(e, 'details') and getattr(e, 'details', {}).get("type") == "already_applied":
                    # If hybrid mode says already applied, trust it
                    logger.info("Hybrid mode detected hunks already applied")
                    for hunk_id, tracker in pipeline.result.hunks.items():
                        if tracker.status == HunkStatus.PENDING:
                            pipeline.update_hunk_status(
                                hunk_id=hunk_id,
                                stage=PipelineStage.DIFFLIB,
                                status=HunkStatus.ALREADY_APPLIED
                            )
                    return False
                elif error_details.get("status") == "partial" and _partial_changes_file(
                        file_path, error_details.get("partial_content")):
                    # Partial success - some hunks applied, write the changes
                    logger.info(f"Partial success in hybrid mode: {len(error_details.get('failures', []))} hunks failed")
                    
                    # Get the partial content from the exception
                    partial_content = error_details.get('partial_content')
                    if not partial_content:
                        logger.error("Partial status but no partial_content in error details")
                        return False
                    
                    # Write the modified content that was generated before the exception
                    write_preserving_line_endings(file_path, partial_content)
                    logger.info(f"Successfully wrote partial changes to {file_path}")
                    
                    pipeline.result.changes_written = True
                    
                    # Get list of failed hunk IDs from the error details
                    # Map difflib hunk numbers to pipeline hunk IDs
                    difflib_failed = [f['details'].get('hunk') for f in error_details.get('failures', []) if 'hunk' in f.get('details', {})]
                    failed_hunk_ids = [hunk_id_mapping.get(h, h) for h in difflib_failed]
                    
                    # Mark successful hunks as succeeded, failed ones as FAILED
                    for hunk_id, tracker in pipeline.result.hunks.items():
                        if tracker.status == HunkStatus.PENDING:
                            if hunk_id in failed_hunk_ids:
                                pipeline.update_hunk_status(
                                    hunk_id=hunk_id,
                                    stage=PipelineStage.DIFFLIB,
                                    status=HunkStatus.FAILED,
                                    error_details={"error": "Hunk failed in difflib stage"}
                                )
                                logger.info(f"Hunk #{hunk_id} failed in difflib stage, marked as FAILED")
                            else:
                                # Mark as succeeded with confidence from hunk data
                                hunk_confidence = tracker.hunk_data.get('correction_confidence', 0.0)
                                pipeline.update_hunk_status(
                                    hunk_id=hunk_id,
                                    stage=PipelineStage.DIFFLIB,
                                    status=HunkStatus.SUCCEEDED,
                                    confidence=hunk_confidence
                                )
                                logger.info(f"Marked hunk #{hunk_id} as SUCCEEDED in difflib stage (confidence: {hunk_confidence:.2f})")
                    
                    return True
                else:
                    # Fall back to regular difflib mode
                    # Truncate error message to avoid log spam from partial_content
                    error_str = str(e)
                    if len(error_str) > 300:
                        error_str = error_str[:300] + "... [truncated]"
                    logger.info(f"Falling back to regular difflib mode due to: {error_str}")
                    try:
                        # Use the correct function signature for apply_diff_with_difflib
                        modified_content = apply_diff_with_difflib(file_path, git_diff, hunks_to_skip)
                        if modified_content is None:
                            logger.error("apply_diff_with_difflib returned None")
                            # Mark all pending hunks as failed
                            for hunk_id, tracker in pipeline.result.hunks.items():
                                if tracker.status == HunkStatus.PENDING:
                                    pipeline.update_hunk_status(
                                        hunk_id=hunk_id,
                                        stage=PipelineStage.DIFFLIB,
                                        status=HunkStatus.FAILED,
                                        error_details={"error": "apply_diff_with_difflib returned None"}
                                    )
                            return False
                        
                        # CRITICAL VERIFICATION: Check if the content actually changed
                        if modified_content == original_content:
                            logger.warning("Regular difflib mode claimed success but no changes were made to the content")
                            # This could be a case where the changes were already applied
                            # Double-check if hunks are already applied
                            all_already_applied = True
                            for i, hunk in enumerate(hunks, 1):
                                hunk_applied = False
                                hunk_id = hunk.get('number', i)
                                # Check if this hunk is already applied anywhere in the file
                                from ..validation.validators import detect_malformed_state, extract_diff_changes, _validate_removal_content
                                _malformed = detect_malformed_state(original_lines, hunk)
                                for pos in range(len(original_lines) + 1):
                                    if _malformed:
                                        hunk_applied = False
                                        break
                                    
                                    # ADDITIONAL CHECK: For hunks with removals, ensure removal content actually exists
                                    removed_lines, _ = extract_diff_changes(hunk)
                                    if removed_lines and not _validate_removal_content(original_lines, removed_lines, pos):
                                        logger.info(f"Hunk #{hunk_id} removal validation failed - not marking as already applied")
                                        hunk_applied = False
                                        break
                                    
                                    if is_hunk_already_applied(original_lines, hunk, pos, _malformed=_malformed):
                                        hunk_applied = True
                                        logger.info(f"Verified hunk #{hunk_id} is already applied at position {pos}")
                                        break
                                if not hunk_applied:
                                    all_already_applied = False
                                    break
                            
                            if all_already_applied:
                                # All hunks were actually already applied
                                logger.info("Verified all hunks were already applied")
                                for hunk_id, tracker in pipeline.result.hunks.items():
                                    if tracker.status == HunkStatus.PENDING:
                                        pipeline.update_hunk_status(
                                            hunk_id=hunk_id,
                                            stage=PipelineStage.DIFFLIB,
                                            status=HunkStatus.ALREADY_APPLIED
                                        )
                                        logger.info(f"Marked hunk #{hunk_id} as ALREADY_APPLIED")
                                
                                # Explicitly add all hunks to already_applied_hunks
                                for i, hunk in enumerate(hunks, 1):
                                    hunk_id = hunk.get('number', i)
                                    if hunk_id not in pipeline.result.already_applied_hunks:
                                        pipeline.result.already_applied_hunks.append(hunk_id)
                                
                                pipeline.result.status = "success"
                                # Set changes_written to False since no actual changes were made
                                pipeline.result.changes_written = False
                                return False
                            else:
                                # Hunks were not applied and no changes were made
                                logger.warning("Hunks were not already applied but no changes were made")
                                for hunk_id, tracker in pipeline.result.hunks.items():
                                    if tracker.status == HunkStatus.PENDING:
                                        pipeline.update_hunk_status(
                                            hunk_id=hunk_id,
                                            stage=PipelineStage.DIFFLIB,
                                            status=HunkStatus.FAILED,
                                            error_details={"error": "No changes were applied despite success claim"}
                                        )
                                        logger.info(f"Marked hunk #{hunk_id} as FAILED due to no actual changes")
                                # Set changes_written to False since no actual changes were made
                                pipeline.result.changes_written = False
                                return False
                        
                        modified_lines = modified_content.splitlines(True)

                        # Write changes only if we got modified content
                        write_preserving_line_endings(file_path, modified_content)
                        logger.info(f"Successfully wrote changes to {file_path}")
                        logger.info("Successfully applied diff with regular difflib mode - verified content changes")
                        
                        # Update all hunks to SUCCEEDED regardless of previous status
                        for hunk_id, tracker in pipeline.result.hunks.items():
                            hunk_confidence = tracker.hunk_data.get('correction_confidence', 0.0)
                            pipeline.update_hunk_status(
                                hunk_id=hunk_id,
                                stage=PipelineStage.DIFFLIB,
                                status=HunkStatus.SUCCEEDED,
                                confidence=hunk_confidence
                            )
                            logger.info(f"Marked hunk #{hunk_id} as SUCCEEDED in regular difflib mode (confidence: {hunk_confidence:.2f})")
                        
                        pipeline.result.changes_written = True
                        return True
                    except PatchApplicationError as inner_e:
                        logger.error(f"Error in regular difflib mode: {str(inner_e)}")
                        
                        # CRITICAL FIX: Check if this is a partial success
                        # The exception may contain information about successfully applied hunks
                        if hasattr(inner_e, 'details'):
                            details = inner_e.details
                            
                            # Check if this is a partial success (some hunks applied)
                            if details.get("status") == "partial":
                                logger.info("Regular difflib mode had partial success - preserving successful hunks")
                                
                                # Read the current file content to check if changes were made
                                try:
                                    with open(file_path, 'r', encoding='utf-8') as f:
                                        current_content = f.read()
                                    
                                    # If content changed, we have partial success
                                    if current_content != original_content:
                                        logger.info("File was modified despite exception - marking as partial success")
                                        pipeline.result.changes_written = True
                                        
                                        # Mark failed hunks from the exception details
                                        failures = details.get("failures", [])
                                        failed_hunk_ids = set()
                                        
                                        for failure in failures:
                                            hunk_idx = failure.get("details", {}).get("hunk")
                                            if hunk_idx:
                                                failed_hunk_ids.add(hunk_idx)
                                                pipeline.update_hunk_status(
                                                    hunk_id=hunk_idx,
                                                    stage=PipelineStage.DIFFLIB,
                                                    status=HunkStatus.FAILED,
                                                    error_details=failure.get("details"),
                                                    confidence=failure.get("details", {}).get("confidence", 0.0)
                                                )
                                                logger.info(f"Marked hunk #{hunk_idx} as FAILED from partial success")
                                        
                                        # Mark remaining pending hunks as succeeded (since file was modified)
                                        for hunk_id, tracker in pipeline.result.hunks.items():
                                            if tracker.status == HunkStatus.PENDING and hunk_id not in failed_hunk_ids:
                                                hunk_confidence = tracker.hunk_data.get('correction_confidence', 0.0)
                                                pipeline.update_hunk_status(hunk_id=hunk_id, stage=PipelineStage.DIFFLIB, status=HunkStatus.SUCCEEDED, confidence=hunk_confidence)
                                                logger.info(f"Marked hunk #{hunk_id} as SUCCEEDED (partial success, confidence: {hunk_confidence:.2f})")
                                        
                                        return True  # Partial success is still success
                                except Exception as read_error:
                                    logger.error(f"Failed to verify file changes: {read_error}")
                        
                        return False
                    except Exception as inner_e:
                        logger.error(f"Error in regular difflib mode: {str(inner_e)}")
                        return False
            
        except PatchApplicationError as e:
            if e.details.get("type") == "already_applied":
                logger.info("Difflib detected hunks already applied")
                # Mark all pending hunks as already applied
                for hunk_id, tracker in pipeline.result.hunks.items():
                    if tracker.status == HunkStatus.PENDING:
                        pipeline.update_hunk_status(
                            hunk_id=hunk_id,
                            stage=PipelineStage.DIFFLIB,
                            status=HunkStatus.ALREADY_APPLIED
                        )
                        logger.info(f"Marked hunk #{hunk_id} as ALREADY_APPLIED")
                return False
            else:
                # Handle failures from difflib
                logger.error(f"Difflib application failed: {str(e)}")
                failures = e.details.get("failures", [])
                
                # Map failures to hunks
                for failure in failures:
                    hunk_idx = failure.get("details", {}).get("hunk")
                    if hunk_idx:
                        pipeline.update_hunk_status(
                            hunk_id=hunk_idx,
                            stage=PipelineStage.DIFFLIB,
                            status=HunkStatus.FAILED,
                            error_details=failure.get("details"),
                            confidence=failure.get("details", {}).get("confidence", 0.0)
                        )
                        logger.info(f"Marked hunk #{hunk_idx} as FAILED with confidence {failure.get('details', {}).get('confidence', 0.0)}")
                
                # Mark any remaining pending hunks as failed
                for hunk_id, tracker in pipeline.result.hunks.items():
                    if tracker.status == HunkStatus.PENDING:
                        pipeline.update_hunk_status(
                            hunk_id=hunk_id,
                            stage=PipelineStage.DIFFLIB,
                            status=HunkStatus.FAILED,
                            error_details={"error": str(e)}
                        )
                        logger.info(f"Marked remaining hunk #{hunk_id} as FAILED")
                
                return False
    except Exception as e:
        logger.error(f"Error in difflib stage: {str(e)}")
        hunks_marked_failed = []
        hunk_ids_to_process = list(pipeline.result.hunks.keys())
        for current_hunk_id in hunk_ids_to_process:
            tracker = pipeline.result.hunks[current_hunk_id]
            if tracker.status == HunkStatus.PENDING:
                pipeline.update_hunk_status(
                    hunk_id=current_hunk_id,
                    stage=PipelineStage.DIFFLIB,
                    status=HunkStatus.FAILED,
                    error_details={"error": str(e)}
                )
                hunks_marked_failed.append(current_hunk_id)
        # Truncate error to avoid log spam
        error_str = str(e)
        if len(error_str) > 200:
            error_str = error_str[:200] + "..."
        logger.info(f"Marked hunks {hunks_marked_failed} as FAILED due to exception: {error_str}")
        return False

def run_llm_resolver_stage(pipeline: DiffPipeline, file_path: str, git_diff: str, original_lines: List[str]) -> bool:
    """
    Run the LLM resolver stage of the pipeline.
    This is a stub for now and will be implemented in the future.
    
    Args:
        pipeline: The diff pipeline
        file_path: Path to the file to modify
        git_diff: The git diff to apply
        original_lines: The original file content as a list of lines
        
    Returns:
        True if any changes were written, False otherwise
    """
    logger.info("Starting LLM resolver stage...")
    
    # This is a stub for now
    # In the future, this would use an LLM to resolve complex cases
    
    # Mark all pending hunks as failed for now
    for hunk_id, tracker in pipeline.result.hunks.items():
        if tracker.status == HunkStatus.PENDING:
            pipeline.update_hunk_status(
                hunk_id=hunk_id,
                stage=PipelineStage.LLM_RESOLVER,
                status=HunkStatus.FAILED,
                error_details={"error": "LLM resolver not implemented yet"}
            )
    
    return False
def verify_hunks_with_file_content(pipeline: DiffPipeline, hunk_status: Dict[int, Dict[str, Any]]) -> None:
    """
    Verify hunks that were marked as "needs_verification" by checking the actual file content.
    
    Args:
        pipeline: The pipeline instance
        hunk_status: Dictionary mapping hunk IDs to status information
    """
    
    # Use cached file content from pipeline
    file_content, file_lines = pipeline.get_file_content()
    
    if not file_content and not file_lines:
        logger.warning(f"File not found: {pipeline.file_path}")
        # Mark all needs_verification hunks as failed
        for hunk_id, status in hunk_status.items():
            if status.get("status") == "needs_verification":
                hunk_status[hunk_id]["status"] = "failed"
                hunk_status[hunk_id]["error"] = "File not found"
        return
        
    # Use cached parsed hunks from pipeline
    try:
        hunks = pipeline.get_parsed_hunks()
    except Exception as e:
        logger.error(f"Error parsing diff: {str(e)}")
        # Mark all needs_verification hunks as failed
        for hunk_id, status in hunk_status.items():
            if status.get("status") == "needs_verification":
                hunk_status[hunk_id]["status"] = "failed"
                hunk_status[hunk_id]["error"] = f"Error parsing diff: {str(e)}"
        return
        
    # Verify each hunk that needs verification
    for hunk_id, status in hunk_status.items():
        if status.get("status") == "needs_verification":
            # Find the corresponding hunk in the parsed hunks
            hunk = None
            for h in hunks:
                if h.get('number') == hunk_id:
                    hunk = h
                    break
                    
            if not hunk:
                logger.warning(f"Could not find hunk {hunk_id} in parsed hunks")
                hunk_status[hunk_id]["status"] = "failed"
                hunk_status[hunk_id]["error"] = "Could not find hunk in parsed diff"
                continue
                
            # Get the position where the hunk was supposedly applied
            pos = status.get("position", 0)
            if pos <= 0:
                logger.warning(f"Invalid position {pos} for hunk {hunk_id}")
                hunk_status[hunk_id]["status"] = "failed"
                hunk_status[hunk_id]["error"] = "Invalid position"
                continue
                
            # Adjust position to 0-based index
            pos = pos - 1
                
            # Check if the hunk is actually already applied at this position
            is_applied = is_hunk_already_applied(file_lines, hunk, pos)
            
            if is_applied:
                logger.info(f"Verified hunk {hunk_id} is already applied at position {pos}")
                hunk_status[hunk_id]["status"] = "already_applied"
            else:
                logger.info(f"Verified hunk {hunk_id} is NOT already applied at position {pos}")
                # Mark as failed so it will be tried with other methods
                hunk_status[hunk_id]["status"] = "failed"
                hunk_status[hunk_id]["error"] = "Not already applied despite patch command indication"
