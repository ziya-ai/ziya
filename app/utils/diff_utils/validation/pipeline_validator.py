"""
Pipeline-based diff validation using the EXACT same pipeline as actual application.

This ensures validation results are 100% accurate to what would happen during
actual application, with per-hunk detailed feedback.
"""

import logging
import os
import tempfile
import shutil
from typing import Dict, Any, List, Optional
from app.utils.logging_utils import logger
from ..parsing.diff_parser import extract_target_file_from_diff
from ..pipeline.pipeline_manager import apply_diff_pipeline


def missing_target_feedback(file_path: str, project_root: str) -> str:
    """Feedback for a patch whose target is not under the project root.

    Names the root that was checked, and when the same relative path DOES
    resolve under the server's launch directory (ZIYA_USER_CODEBASE_DIR, or
    the process cwd -- where the shell tool runs, so where a model that
    looked the file up with `ls` anchored its path), says so: either the
    project-relative path for that file, or that the file is outside the
    project and cannot be patched from here. Without this the model has no
    way to tell a typo from a wrong root and re-emits the same diff.
    """
    lines = [
        f"❌ Target file does not exist: {file_path}",
        f"Paths in a diff are relative to the project root, {project_root}.",
    ]
    real_root = os.path.realpath(project_root)
    for other in (os.environ.get("ZIYA_USER_CODEBASE_DIR"), os.getcwd()):
        if not other or os.path.realpath(other) == real_root:
            continue
        candidate = os.path.join(other, file_path)
        if not os.path.exists(candidate):
            continue
        real_candidate = os.path.realpath(candidate)
        if real_candidate.startswith(real_root + os.sep):
            rel = os.path.relpath(real_candidate, real_root)
            lines.append(
                f"That path resolves under {other} (the shell's working directory), "
                f"not the project root. Inside the project the same file is {rel}; "
                f"re-emit the diff with that path."
            )
        else:
            lines.append(
                f"That path resolves under {other} (the shell's working directory), "
                f"which is outside the project root, so no diff can be applied to it "
                f"from here. Do not re-emit the same diff; tell the user the file is "
                f"outside the project."
            )
        return "\n".join(lines)
    lines.append(
        "Verify the file path or mark as new file creation with:\n"
        "new file mode 100644\n--- /dev/null"
    )
    lines.append(
        "If the file you mean is outside the project root, no diff can be applied "
        "to it from here: do not re-emit the diff, tell the user the file is "
        "outside the project."
    )
    return "\n".join(lines)


def unreachable_target_feedback(full_path: str, project_root: str) -> Optional[str]:
    """Feedback for a patch whose target Apply will refuse, or None.

    /api/apply-changes accepts a target under the project root or under a
    folder the user added to the project (is_path_explicitly_allowed) and
    refuses every other path.  The validator used to check only that the
    file exists, so an absolute-path diff for a file elsewhere on disk
    validated cleanly and then failed at the click, with nothing said to
    the model or the user beforehand.
    """
    try:
        from app.services.folder_service import is_path_explicitly_allowed
    except Exception:  # noqa: BLE001 -- no folder service, nothing to check against
        return None
    resolved = os.path.abspath(full_path)
    root = os.path.abspath(project_root)
    if is_path_explicitly_allowed(resolved, root):
        return None
    return "\n".join([
        f"❌ Target file is outside the project: {resolved}",
        f"A diff can be applied only under the project root, {root}, or under a "
        f"folder the user added to this project as an external path.",
        "Apply will refuse this diff. Do not re-emit it. Tell the user the file is "
        "outside the project and cannot be changed from this conversation, and that "
        "they can open its directory as a project or add it as an external path.",
    ])


def validate_diff_with_full_pipeline(
    diff_content: str,
    file_path: Optional[str] = None
) -> Dict[str, Any]:
    """
    Validate a diff using the EXACT same pipeline as actual application.
    
    This creates a temporary copy of the file and runs the complete pipeline
    to get accurate per-hunk validation results.
    
    Args:
        diff_content: The git diff to validate
        file_path: Optional file path (will be extracted from diff if not provided)
        
    Returns:
        Dictionary with detailed validation results:
        {
            "can_apply": bool,                    # True if all/some hunks succeeded
            "status": str,                        # "success", "partial", or "error"
            "file_path": str,                     # Target file path
            "total_hunks": int,                   # Total number of hunks
            "succeeded_hunks": list[int],         # Hunk IDs that succeeded
            "failed_hunks": list[int],            # Hunk IDs that failed
            "already_applied_hunks": list[int],   # Hunk IDs already applied
            "hunk_details": dict,                 # Per-hunk status details
            "recommendation": str,                # What to fix
            "model_feedback": str                 # Formatted feedback for LLM
        }
    """
    logger.info("Validating diff with full pipeline...")
    
    result = {
        "can_apply": False,
        "status": "error",
        "file_path": "",
        "total_hunks": 0,
        "succeeded_hunks": [],
        "failed_hunks": [],
        "already_applied_hunks": [],
        "hunk_details": {},
        "recommendation": "",
        "model_feedback": ""
    }
    
    # Extract file path if not provided
    if not file_path:
        file_path = extract_target_file_from_diff(diff_content)
        if not file_path:
            result["recommendation"] = "Add proper diff headers (diff --git, ---, +++)"
            result["model_feedback"] = f"❌ Could not extract file path from diff. Regenerate with complete headers:\ndiff --git a/file.ext b/file.ext\n--- a/file.ext\n+++ b/file.ext"
            return result
    
    result["file_path"] = file_path
    
    # Get the user codebase directory
    try:
        from app.context import get_project_root_or_none
        codebase_dir = get_project_root_or_none() or os.environ.get("ZIYA_USER_CODEBASE_DIR")
    except ImportError:
        codebase_dir = os.environ.get("ZIYA_USER_CODEBASE_DIR")
    if not codebase_dir:
        result["model_feedback"] = "❌ System error: codebase directory not configured"
        return result
    
    full_path = os.path.join(codebase_dir, file_path)

    # Same containment rule as /api/apply-changes, checked before existence:
    # a file that exists but that Apply will refuse is not a valid target.
    unreachable = unreachable_target_feedback(full_path, codebase_dir)
    if unreachable:
        result["recommendation"] = "Target is outside the project; tell the user"
        result["model_feedback"] = unreachable
        return result

    # Check if this is a new file creation
    is_new_file = "new file mode" in diff_content or "--- /dev/null" in diff_content
    
    # If not a new file, check that target exists
    if not is_new_file and not os.path.exists(full_path):
        result["model_feedback"] = missing_target_feedback(file_path, codebase_dir)
        return result
    
    # Create a temporary directory for validation
    with tempfile.TemporaryDirectory() as temp_dir:
        temp_file_path = os.path.join(temp_dir, os.path.basename(file_path))
        
        # Copy original file to temp location (if it exists)
        if os.path.exists(full_path):
            shutil.copy2(full_path, temp_file_path)
        
        # Redirect the pipeline to the temp directory using the request-scoped
        # ContextVar instead of mutating the process-global env var.
        from app.context import set_project_root, get_project_root
        original_context_root = get_project_root()
        set_project_root(temp_dir)
        
        # Suppress noisy warnings during validation (dry-run mode)
        diff_logger = logging.getLogger('app.utils.diff_utils')
        atomic_logger = logging.getLogger('app.utils.diff_utils.application.atomic_applier')
        original_diff_level = diff_logger.level
        original_atomic_level = atomic_logger.level
        
        # Set to ERROR to suppress WARNING during dry-run
        diff_logger.setLevel(logging.ERROR)
        atomic_logger.setLevel(logging.ERROR)
        
        try:
            # Run the EXACT same pipeline that would be used for real application
            logger.info(f"🔍 VALIDATION: Running pipeline on temp file: {temp_file_path}")
            logger.info(f"🔍 VALIDATION: Diff content preview: {diff_content[:200]}")
            
            pipeline_result = apply_diff_pipeline(
                git_diff=diff_content,
                file_path=temp_file_path,
                request_id=f"validation-{os.getpid()}"
            )
            
            logger.info(f"🔍 VALIDATION: Pipeline result: {pipeline_result}")
            
            # Extract results
            result["status"] = pipeline_result.get("status", "error")
            result["succeeded_hunks"] = pipeline_result.get("succeeded", [])
            result["failed_hunks"] = pipeline_result.get("failed", [])
            result["already_applied_hunks"] = pipeline_result.get("already_applied", [])
            result["hunk_details"] = pipeline_result.get("hunk_statuses", {})
            result["total_hunks"] = len(result["succeeded_hunks"]) + len(result["failed_hunks"]) + len(result["already_applied_hunks"])
            
            # ANY failure means regeneration required
            has_any_failure = len(result["failed_hunks"]) > 0
            result["can_apply"] = not has_any_failure
            
            # Generate model feedback ONLY on failure
            if has_any_failure:
                result["model_feedback"] = format_model_feedback(
                    file_path=file_path,
                    status=result["status"],
                    succeeded=result["succeeded_hunks"],
                    failed=result["failed_hunks"],
                    already_applied=result["already_applied_hunks"],
                    hunk_details=result["hunk_details"]
                )
            elif result["status"] == "error" and result["total_hunks"] == 0:
                # Zero-hunks early-return path (e.g. bare "@@" header): the
                # pipeline bailed before building hunk objects, so failed_hunks
                # is empty and format_model_feedback would never run. The real
                # diagnostic ("parsed to zero hunks ... expected '@@ -n,m +n,m @@'")
                # lives in the pipeline's `error` field — surface it as
                # model_feedback so the regeneration prompt actually tells the
                # model what was wrong, instead of an empty Problem section.
                result["model_feedback"] = (
                    pipeline_result.get("error")
                    or "Diff could not be parsed into any hunks — the hunk "
                       "header is malformed or missing. Each hunk must start "
                       "with '@@ -<old_start>,<old_count> +<new_start>,<new_count> @@'."
                )
                
                # Generate recommendation
                if result["status"] == "partial":
                    result["recommendation"] = f"Regenerate hunks {result['failed_hunks']} with accurate context"
                else:
                    result["recommendation"] = "Regenerate entire diff with complete context from current file state"
            
            logger.info(f"Validation complete: {result['status']} - {len(result['succeeded_hunks'])}/{result['total_hunks']} hunks OK")
            
        finally:
            # Restore original log levels
            diff_logger.setLevel(original_diff_level)
            atomic_logger.setLevel(original_atomic_level)
            # Restore request-scoped project root
            set_project_root(original_context_root)
    
    return result


def format_model_feedback(
    file_path: str,
    status: str,
    succeeded: List[int],
    failed: List[int],
    already_applied: List[int],
    hunk_details: Dict[str, Any]
) -> str:
    """
    Format detailed feedback for the model about validation failures.
    Only called when there are failures.
    """
    feedback_parts = [
        f"The diff for {file_path} cannot be applied. Please provide a corrected diff."
    ]
    
    # Only report failed hunks
    feedback_parts.append(f"\nFailed hunks:")
    for hunk_id in failed:
        hunk_status = hunk_details.get(str(hunk_id), {})
        stage = hunk_status.get("stage", "unknown")
        error_details = hunk_status.get("error_details", {})
        
        if isinstance(error_details, dict):
            error_type = error_details.get("error", "unknown error")
            error_msg = error_details.get("details", "")
        else:
            error_type = str(error_details)
            error_msg = ""
        
        feedback_parts.append(f"- Hunk #{hunk_id}: {error_type}")
        if error_msg:
            feedback_parts.append(f"  ({error_msg})")
    
    feedback_parts.append(
        f"\nRegenerate hunks {', '.join(map(str, failed))} with accurate line numbers "
        f"and at least 5 context lines. Use the current file content above."
    )
    
    return "\n".join(feedback_parts)
