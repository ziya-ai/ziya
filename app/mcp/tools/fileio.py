"""
FileIO builtin MCP tools for agentic file operations.

Provides read, write, and list operations gated by the project-level
write policy.  The agent can always read files and list directories
within the project.  Writes are only allowed to paths approved by
WritePolicyManager (safe_write_paths + allowed_write_patterns).

Default safe paths (.ziya/, /tmp/) are always writable, so the agent
can track state in .ziya/ without any project configuration.  Projects
that want the agent to maintain design documents can add patterns like
"design/*.md" to their allowed_write_patterns.

Security:
  - All paths are resolved relative to the project root.
  - Path traversal (../) is rejected before any I/O.
  - Write operations are gated by WritePolicyManager.is_write_allowed().
  - Blocked writes include the list of approved paths so the model can
    self-correct.
"""

import asyncio
import fnmatch
import re
import os
import time
from pathlib import Path
from typing import Any, Dict, List, Optional

from pydantic import BaseModel, Field

from app.mcp.tools.base import BaseMCPTool
from app.utils.logging_utils import logger


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _get_safe_write_paths() -> list:
    """Return the safe_write_paths from the current write policy."""
    from app.config.write_policy import get_write_policy_manager
    return get_write_policy_manager().policy.get("safe_write_paths", [])


def _get_task_writable_prefixes() -> list:
    """Absolute paths the active task scope (or a packaged agent on in the
    conversation) grants for writing.  ``file_write`` refuses any path
    outside the project root before the write policy is consulted, so a
    grant for a directory outside it has to be recognised here as well."""
    from app.context import get_task_writable_paths
    out: list = []
    for entry in get_task_writable_paths() or []:
        try:
            raw = os.path.expanduser((entry.get("path") or "").strip())
        except AttributeError:
            continue
        if raw and os.path.isabs(raw):
            out.append(raw)
    return out


def _resolve_and_validate(relative_path: str, workspace_path: str, allowed_absolute_prefixes: list = None) -> Path:
    """
    Resolve *relative_path* against *workspace_path* and ensure the result
    does not escape the workspace via ``..`` traversal.

    Returns the resolved absolute Path on success.
    Raises ValueError on traversal or empty-path violations.
    """
    if not relative_path or not relative_path.strip():
        raise ValueError("path must not be empty")

    cleaned = relative_path.strip().strip("'\"")

    # Reject obvious traversal before any I/O
    if ".." in cleaned.split(os.sep) or ".." in cleaned.split("/"):
        raise ValueError(f"path traversal ('..') is not allowed: {cleaned}")

    base = Path(workspace_path).resolve()
    # Check containment on the lexical (pre-symlink-resolution) path so that
    # symlinks inside the project that point outside it are still accessible.
    # The symlink's presence inside the project tree is sufficient authority.
    lexical = (base / cleaned)
    try:
        lexical.relative_to(base)
    except ValueError:
        resolved = Path(cleaned).resolve() if os.path.isabs(cleaned) else lexical
        # The lexical check above can spuriously fail for an absolute path
        # that IS legitimately inside the project when an ancestor of
        # `workspace_path` resolves through a symlink (e.g. macOS
        # /var/folders/... -> /private/var/folders/...): `base` is already
        # resolved, but `lexical` (built from the raw absolute `cleaned`)
        # is not, so `relative_to` compares an unresolved path against a
        # resolved one. Re-check containment on the resolved path before
        # falling through to the external-prefix / traversal-error path.
        if os.path.isabs(cleaned):
            try:
                resolved.relative_to(base)
                return resolved
            except ValueError:
                pass
        if allowed_absolute_prefixes and os.path.isabs(cleaned):
            if _is_under_allowed_prefix(resolved, allowed_absolute_prefixes):
                return resolved
        raise ValueError(
            f"resolved path escapes project root: {resolved} is not under {base}"
        )
    # Resolve symlinks for the actual I/O path, now that containment is confirmed.
    return lexical.resolve()


def _is_under_allowed_prefix(resolved: Path, prefixes: list) -> bool:
    """Return True if *resolved* falls under any of the allowed absolute prefixes."""
    for prefix in prefixes:
        if not (prefix.startswith("/") or os.path.isabs(prefix)):
            continue
        # Resolve the prefix too so symlinks like /tmp -> /private/tmp
        # are handled correctly on macOS; also check the literal form.
        # Path comparison is per component, and case-insensitive on Windows.
        for allowed in (Path(prefix).resolve(), Path(prefix)):
            if resolved == allowed or allowed in resolved.parents:
                return True
    return False


def _get_project_root(kwargs: Dict[str, Any]) -> str:
    """
    Determine the project root from tool kwargs or the request context.
    The streaming executor injects ``_workspace_path``; fall back to the
    request-scoped ContextVar and finally the environment variable.
    """
    ws = kwargs.pop("_workspace_path", None)
    if ws and os.path.isdir(ws):
        return ws
    from app.context import get_project_root
    return get_project_root()


def _get_task_readable_prefixes() -> list:
    """Return absolute-path prefixes the active task is granted read access to.

    Built from the ``_task_readable_paths`` contextvar.  Each entry
    becomes a string suitable for ``allowed_absolute_prefixes`` in
    ``_resolve_and_validate``.  Symlinks/``~`` are expanded; relative
    entries (which would be inside the project root anyway and thus
    already permitted) are skipped.

    Returns an empty list when no task scope is active or the list
    contains no out-of-project entries.
    """
    from app.context import get_task_readable_paths
    entries = get_task_readable_paths() or []
    out: list = []
    for entry in entries:
        try:
            raw = (entry.get("path") or "").strip()
            if not raw:
                continue
            expanded = os.path.expanduser(raw)
            # Inside-project reads are always allowed by ``_resolve_and_validate``
            # via the project_root containment check; only out-of-project
            # entries need to appear in this allowlist.
            if not os.path.isabs(expanded):
                continue
            out.append(expanded)
        except Exception:
            continue
    return out


def _get_include_dir_prefixes() -> list:
    """Return absolute-path prefixes for user-approved external paths.

    Two independent mechanisms feed this allowlist:

    1. ``--include`` CLI flag / ``ZIYA_INCLUDE_DIRS`` env var — set once
       at process launch.
    2. The "Add External Path" feature exposed via Project Settings
       (``/api/add-explicit-paths``), which is the mechanism actually
       used in practice.  Approved paths live in the in-memory
       ``app.services.folder_service._explicit_external_paths`` set,
       which is populated both when a path is added during the running
       session and when it is restored from persisted
       ``ProjectStorage`` settings (``externalPaths``) at startup.
       ``app/utils/file_utils.py`` already trusts this same set as the
       allowlist for ``[external]``-prefixed chat-context paths — this
       reuses that precedent rather than introducing a second source
       of truth.

    These paths are surfaced in the file tree and can be added to chat
    context, but were not previously recognized by
    ``_resolve_and_validate``, so read-only tools (``file_read``,
    ``file_list``, ``pdf_outline``/``pdf_read_pages``/``pdf_search``)
    rejected them as "outside the allowed directories" even after the
    user explicitly approved them via Project Settings.
    Relative entries are skipped: they resolve inside the project root
    and are already permitted by the containment check.
    """
    raw = os.environ.get("ZIYA_INCLUDE_DIRS", "")
    out: list = []
    for entry in raw.split(","):
        entry = entry.strip()
        if not entry:
            continue
        expanded = os.path.expanduser(entry)
        if os.path.isabs(expanded):
            out.append(expanded)

    try:
        from app.services.folder_service import _explicit_external_paths
        for entry in _explicit_external_paths:
            expanded = os.path.expanduser(str(entry).strip())
            if expanded and os.path.isabs(expanded):
                out.append(expanded)
    except Exception:
        pass

    return out


def _get_all_readable_prefixes() -> list:
    """Return the full allowlist of absolute-path prefixes a caller may
    read from: safe-write paths, active task-granted paths,
    user-approved external paths (``--include``/``ZIYA_INCLUDE_DIRS``
    and Project Settings "Add External Path"), and user-global skill
    directories (agentskills.io asks clients to allowlist skill dirs so
    bundled scripts/references are readable; project skills are already
    inside the project root).

    Any read-oriented tool (``file_read``, ``file_list``, the ``pdf_*``
    tools, ``context_add_file``, and future tools) should build its
    ``allowed_absolute_prefixes`` from this single function instead of
    hand-assembling the lists, so that a newly recognized path
    source only needs to be added here once.
    """
    from app.utils.skill_resources import readable_skill_dirs
    return (_get_safe_write_paths() + _get_task_readable_prefixes()
            + _get_include_dir_prefixes() + readable_skill_dirs())


def _validate_readable(path_str: str, project_root: str) -> Path:
    """_resolve_and_validate against the full read allowlist.  Raises ValueError."""
    return _resolve_and_validate(path_str, project_root,
                                 allowed_absolute_prefixes=_get_all_readable_prefixes())


async def _validate_readable_async(path_str: str, project_root: str) -> Path:
    """_validate_readable in a worker thread.  Building the allowlist walks
    every user skills root; each stat gives up the GIL, and with ~300
    threads busy every one waited for it back, holding the event loop
    (stall report of 2026-12-07, pdf_read_pages).  Raises ValueError."""
    return await asyncio.to_thread(_validate_readable, path_str, project_root)


def _check_task_scope_write(relative_path: str, project_root: str) -> bool:
    """Return True iff an active task scope grants write to *relative_path*.

    Task scope is additive on top of the base WritePolicy: if the base
    policy allows the write, this check is irrelevant; if it doesn't,
    a task scope grant can still permit it.  When no task scope is
    active (i.e. we're not inside ``execute_task_block``), this returns
    False and the base policy decides alone.
    """
    from app.context import get_task_writable_paths
    entries = get_task_writable_paths()
    if not entries:
        return False
    if not project_root:
        return False
    raw = (relative_path or "").strip().strip("'\"")
    expanded = os.path.expanduser(raw)
    target_abs = expanded if os.path.isabs(expanded) else os.path.join(project_root, expanded)
    target_norm = os.path.normpath(target_abs)
    root_norm = os.path.normpath(project_root)
    rel = (
        target_norm[len(root_norm):].lstrip(os.sep)
        if target_norm.startswith(root_norm) else raw
    )
    for entry in entries:
        try:
            # Glob grant (CLI task write_patterns) — match project-relative path
            # and basename, mirroring WritePolicyManager.allowed_write_patterns.
            pat = (entry.get("pattern") or "").strip()
            if pat:
                if fnmatch.fnmatch(rel, pat) or fnmatch.fnmatch(os.path.basename(rel), pat):
                    return True
                continue
            ep = (entry.get("path") or "").strip()
            if not ep:
                continue
            ep_abs = ep if os.path.isabs(ep) else os.path.join(root_norm, ep)
            ep_norm = os.path.normpath(ep_abs)
            if entry.get("is_dir"):
                if target_norm == ep_norm or target_norm.startswith(ep_norm + os.sep):
                    return True
            else:
                if target_norm == ep_norm:
                    return True
        except Exception:
            continue
    return False


def _check_write_allowed(relative_path: str, project_root: str, file_exists: bool = True) -> str:
    """
    Check whether a write to *relative_path* is allowed.

    Delegates to ``WritePolicyManager.is_direct_write_allowed`` which
    honours the project's ``direct_write_mode``.  Returns an empty string when allowed, or a human-readable rejection
    message that includes the approved paths (so the model can adjust).
    """
    # PenPal #169 hard floor — checked BEFORE the YOLO and task-scope
    # short-circuits below, because both of those return "" (allowed) without
    # ever reaching WritePolicyManager, so a guard only inside the manager
    # would not cover them. A .py written into app/extensions/ is executed at
    # the next startup regardless of any policy the user has widened.
    from app.config.write_policy import WritePolicyManager
    if WritePolicyManager.is_install_extension_path(relative_path, project_root):
        return ("Writes into the install extension directory are refused: "
                "files there are auto-executed at startup (PenPal #169).")
    # Same placement and reason: YOLO and task scope below return before
    # the manager is consulted.
    if WritePolicyManager.is_server_only_path(relative_path, project_root):
        from app.config.write_policy import SERVER_ONLY_REASON
        return f"'{relative_path}' {SERVER_ONLY_REASON}"
    # YOLO mode: opened up via `/shell yolo` — unrestricted writes in-process
    # (mirrors the shell server's YOLO_MODE env handling).
    if os.environ.get("ZIYA_YOLO_MODE", "").lower() in ("1", "true", "yes"):
        return ""
    # Task scope grant (additive on top of base policy).  Checked first
    # so a Task with explicit write paths can write outside the base
    # allowlist for the duration of its execution.
    if _check_task_scope_write(relative_path, project_root):
        return ""
    from app.config.write_policy import get_write_policy_manager
    pm = get_write_policy_manager()
    allowed, reason = pm.is_direct_write_allowed(relative_path, project_root, file_exists=file_exists)
    return "" if allowed else reason


# ---------------------------------------------------------------------------
# Tool: file_read
# ---------------------------------------------------------------------------

class FileReadInput(BaseModel):
    """Input schema for file_read."""
    path: str = Field(
        ...,
        description="Relative path from the project root to the file to read.",
    )
    max_lines: Optional[int] = Field(
        None,
        description="Maximum number of lines to return.  Omit to read the entire file.",
    )
    offset: Optional[int] = Field(
        None,
        description="1-based line number to start reading from.  Omit to start from the beginning.",
    )


class FileReadTool(BaseMCPTool):
    """Read file content from the project."""

    name: str = "file_read"
    description: str = (
        "Read the contents of a file relative to the project root.  "
        "Supports optional line offset and limit for large files.  "
        "Use this to inspect design documents, state-tracking files in "
        ".ziya/, configuration, or any project file."
    )
    InputSchema = FileReadInput

    async def execute(self, **kwargs) -> Dict[str, Any]:
        project_root = _get_project_root(kwargs)
        path_str: str = kwargs.get("path", "")
        max_lines: Optional[int] = int(kwargs["max_lines"]) if kwargs.get("max_lines") is not None else None
        offset: int = int(kwargs.get("offset") or 1)

        try:
            resolved = await _validate_readable_async(path_str, project_root)
        except ValueError as e:
            return {"error": True, "message": str(e)}

        if not resolved.exists():
            return {"error": True, "message": f"File not found: {path_str}"}
        if not resolved.is_file():
            return {"error": True, "message": f"Not a file: {path_str}"}

        # Route document files (PDF, DOCX, XLSX, PPTX) through the
        # document extractor instead of reading raw bytes as text.
        # Both calls run in a worker: the first probe imports pandas and
        # pdfplumber, and extraction of a large document takes seconds.
        try:
            import asyncio
            from app.utils.document_extractor import is_document_file, extract_document_text
            if await asyncio.to_thread(is_document_file, str(resolved)):
                extracted = await asyncio.to_thread(extract_document_text, str(resolved))
                if extracted is not None:
                    lines = extracted.splitlines(keepends=True)
                    total_lines = len(lines)
                    start = max(0, offset - 1)
                    end = (start + max_lines) if max_lines else total_lines
                    selected = lines[start:end]
                    content = "".join(selected)
                    truncated = end < total_lines
                    meta = f"{total_lines} total lines (extracted from document)"
                    if truncated:
                        meta += f", showing lines {start + 1}–{min(end, total_lines)}"
                    return {"content": content, "metadata": meta, "path": path_str}
                logger.warning(f"Document extraction failed for {path_str}, falling back to raw text read")
        except ImportError:
            pass

        try:
            # Bound the read so a pathologically large file cannot exhaust
            # memory (PenPal #96, CWE-400). read_text() slurps the entire file
            # into memory before the offset/limit slice below ever runs; read
            # at most _MAX_READ_BYTES+1 bytes (the +1 only detects overflow)
            # and flag truncation instead.
            _MAX_READ_BYTES = int(os.environ.get("ZIYA_MAX_FILE_READ_BYTES", str(16 * 1024 * 1024)))
            with open(resolved, "rb") as _fh:
                raw = _fh.read(_MAX_READ_BYTES + 1)
            byte_truncated = len(raw) > _MAX_READ_BYTES
            if byte_truncated:
                raw = raw[:_MAX_READ_BYTES]
            text = raw.decode("utf-8", errors="replace")
        except Exception as exc:
            return {"error": True, "message": f"Cannot read {path_str}: {exc}"}

        lines = text.splitlines(keepends=True)
        total_lines = len(lines)

        # Apply offset / limit
        start = max(0, offset - 1)
        end = (start + max_lines) if max_lines else total_lines
        selected = lines[start:end]
        content = "".join(selected)

        truncated = end < total_lines
        meta = f"{total_lines} total lines"
        if truncated:
            meta += f", showing lines {start + 1}–{min(end, total_lines)}"
        if byte_truncated:
            meta += f" (file exceeded {_MAX_READ_BYTES:,}-byte read cap; content truncated)"

        return {"content": content, "metadata": meta, "path": path_str}


# ---------------------------------------------------------------------------
# Tool: file_write
# ---------------------------------------------------------------------------

class FileWriteInput(BaseModel):
    """Input schema for file_write."""
    path: str = Field(
        ...,
        description="Relative path from the project root to write to.",
    )
    content: str = Field(
        ...,
        description="Full file content to write, or replacement text when using patch mode.",
    )
    create_only: bool = Field(
        False,
        description=(
            "When true, fail if the file already exists.  "
            "Prevents accidental overwrites."
        ),
    )
    patch: Optional[str] = Field(
        None,
        description=(
            "If set, perform a targeted find-and-replace instead of a full "
            "overwrite.  The value of 'patch' is the exact text to find in "
            "the existing file; 'content' is the replacement text.  The file "
            "must already exist."
        ),
    )
    occurrence: Optional[int] = Field(
        None,
        description=(
            "Which occurrence of 'patch' to replace (1-based).  "
            "Special values:\n"
            "  - None (default): replace first occurrence, but error if "
            "multiple matches exist.  Forces the caller to provide "
            "enough context for an unambiguous match.\n"
            "  - 0: replace ALL occurrences.\n"
            "  - N (positive int): replace only the Nth occurrence "
            "(1 = first, 2 = second, etc.).\n"
            "Only used in patch mode."
        ),
    )


def _record_auto_context(resolved, project_root, pre_content):
    """Register a successful write with the current conversation.

    Small files join its context (owner ``auto``); large ones are tracked
    without their content.  See app/utils/auto_context.py and
    design/auto-context-tiers.md.  Never raises.
    """
    try:
        from app.context import get_conversation_id_or_none
        from app.utils.auto_context import record_conversation_write
        return record_conversation_write(
            get_conversation_id_or_none(), project_root, str(resolved),
            pre_content, "file_write")
    except Exception as e:
        logger.debug(f"file_write: auto-context recording skipped: {e}")
        return None


def _lint_hints(path_str: str, project_root: str, resolved, text: str, kwargs: Dict[str, Any],
                region=None) -> list:
    """Advisory lint hints for a written script (spec §7, H7); never raises."""
    try:
        from app.utils import script_lint
        if not script_lint.should_lint(str(resolved), project_root):
            return []
        cid = kwargs.get("conversation_id")
        if not cid:
            from app.context import get_conversation_id_or_none
            cid = get_conversation_id_or_none()
        return script_lint.surface_hints(text, path=str(resolved), conversation_id=cid, region=region)
    except Exception:  # noqa: BLE001 - advisory only
        return []


def _patch_region(existing: str, updated: str, patch: str, content: str,
                  occurrence: Optional[int]):
    """(first_line, last_line), 1-based, of the replaced text in ``updated``.

    Replacements are non-overlapping left to right, as ``str.replace``; for
    occurrence=0 the region spans the first to the last replacement.
    """
    positions = []
    i = existing.find(patch)
    while i != -1 and patch:
        positions.append(i)
        i = existing.find(patch, i + len(patch))
    if not positions:
        return None
    if occurrence == 0:
        chosen = list(range(len(positions)))
    else:
        chosen = [min(max((occurrence or 1) - 1, 0), len(positions) - 1)]
    delta = len(content) - len(patch)
    first_new = positions[chosen[0]] + (chosen[0] * delta if occurrence == 0 else 0)
    last_k = chosen[-1]
    last_new = positions[last_k] + (last_k * delta if occurrence == 0 else 0)
    end_off = last_new + max(len(content) - 1, 0)
    first_line = updated.count("\n", 0, first_new) + 1
    last_line = updated.count("\n", 0, max(end_off, first_new)) + 1
    return first_line, last_line


def _apply_patch_preview(existing: str, patch: str, content: str, occurrence: Optional[int]) -> str:
    """The text execute() would produce in patch mode, for the approval diff."""
    if occurrence == 0:
        return existing.replace(patch, content)
    n = occurrence or 1
    idx = -1
    for _ in range(n):
        idx = existing.find(patch, idx + 1)
        if idx < 0:
            return existing
    return existing[:idx] + content + existing[idx + len(patch):]


class FileWriteTool(BaseMCPTool):
    """Write or patch a file, gated by the project write policy."""

    name: str = "file_write"
    description: str = (
        "Write or patch a file relative to the project root.  "
        "Writes are only allowed to paths approved by the project's write "
        "policy.  By default .ziya/ and /tmp/ are always writable — use "
        ".ziya/ for agentic state tracking files.  Projects may also "
        "allow patterns like 'design/*.md' for maintaining design docs.\n\n"
        "Modes:\n"
        "  - Full write: set 'content' to the complete file body.\n"
        "  - Patch: set 'patch' to the exact text to find and 'content' to "
        "the replacement.  More token-efficient for small edits to large "
        "files.\n"
        "  - Patch with occurrence: set 'occurrence' to 0 for all matches, "
        "or N (1-based) for a specific match.  Default errors on ambiguity.\n"
        "  - Create only: set 'create_only' to true to fail if the file "
        "already exists.\n\n"
        "A write outside the policy is shown to the user with a diff and "
        "runs only if they approve it (for that call only).  If it is "
        "refused, the error includes the list of approved paths so you can "
        "adjust.  A successful write of a .py script may carry advisory "
        "lint_hints ('[rule] L<n>: ...'); they never block the write."
    )
    InputSchema = FileWriteInput
    # The consent gate runs preflight() on every call; an out-of-policy
    # target makes it ask (design/scope-consent.md).
    scope_preflight = True

    async def preflight(self, **kwargs) -> Optional[Dict[str, Any]]:
        """What the approval panel shows for a write outside the write policy.

        None when no approval is needed or possible: the write is allowed, it
        hits the floor (install extensions, outside the project, ``.git``), or
        execute() will reject it for another reason and say why.
        """
        kw = dict(kwargs)
        project_root = _get_project_root(kw)
        path_str = kw.get("path", "") or ""
        try:
            resolved = _resolve_and_validate(path_str, project_root, allowed_absolute_prefixes=_get_safe_write_paths())
        except ValueError:
            return None
        from app.utils import write_grants
        exists = resolved.exists()
        reason, grantable = write_grants.classify(path_str, project_root, exists)
        if not reason or not grantable:
            return None
        content = kw.get("content", "") or ""
        existing = None
        if exists:
            try:
                existing = resolved.read_text(encoding="utf-8")
            except Exception:
                existing = None
        patch = kw.get("patch")
        if patch is not None:
            if existing is None or patch not in existing:
                return None
            new = _apply_patch_preview(existing, patch, content, kw.get("occurrence"))
            mode = "patch"
        else:
            if kw.get("create_only") and exists:
                return None
            new = content
            mode = "overwrite" if exists else "create"
        return {
            "op": "write", "path": path_str, "mode": mode, "exists": exists,
            "bytes": len(new.encode("utf-8")),
            # ``action`` lets an approval be kept for creating new files only
            # (design/scope-consent.md D5).
            "outside_policy": [{"path": path_str, "reason": reason,
                                "action": "create" if not exists else "modify"}],
            "diff": write_grants.write_preview(existing, new, path_str),
        }

    async def execute(self, **kwargs) -> Dict[str, Any]:
        project_root = _get_project_root(kwargs)
        path_str: str = kwargs.get("path", "")
        content: str = kwargs.get("content", "")
        create_only: bool = kwargs.get("create_only", False)
        patch: Optional[str] = kwargs.get("patch")
        occurrence: Optional[int] = kwargs.get("occurrence")

        try:
            resolved = _resolve_and_validate(
                path_str, project_root,
                allowed_absolute_prefixes=_get_safe_write_paths() + _get_task_writable_prefixes())
        except ValueError as e:
            # Append the diff-fallback hint so the agent's next
            # turn has an actionable next step rather than treating
            # the path as unreachable.
            from app.utils.write_rejection_hint import augment_rejection
            return {"error": True, "message": augment_rejection(str(e))}

        exists_before = resolved.exists()

        # Gate writes through the policy, or a per-call grant the user
        # approved for this path (app/utils/write_grants.py).
        from app.utils import write_grants
        rejection = write_grants.check(path_str, project_root, exists_before)
        if rejection:
            from app.utils.write_rejection_hint import augment_rejection
            return {"error": True, "message": augment_rejection(rejection)}

        # -- Patch mode --------------------------------------------------
        if patch is not None:
            if not resolved.exists():
                return {
                    "error": True,
                    "message": f"Cannot patch: file does not exist: {path_str}",
                }
            try:
                existing = resolved.read_text(encoding="utf-8")
            except Exception as exc:
                return {"error": True, "message": f"Cannot read {path_str}: {exc}"}

            if patch not in existing:
                preview = existing[:500] + ("..." if len(existing) > 500 else "")
                return {
                    "error": True,
                    "message": (
                        f"Patch target not found in {path_str}.  "
                        f"The exact text to find was not present.\n"
                        f"File preview:\n{preview}"
                    ),
                }

            count = existing.count(patch)

            # Determine replacement strategy based on occurrence parameter
            if occurrence is None:
                # Default: error on ambiguity to prevent wrong-target patches
                if count > 1:
                    return {
                        "error": True,
                        "message": (
                            f"Patch target is ambiguous: found {count} occurrences "
                            f"in {path_str}.  Include more surrounding context to "
                            f"uniquely identify the target, or set occurrence=0 "
                            f"to replace all, or occurrence=N to replace the Nth match."
                        ),
                    }
                updated = existing.replace(patch, content, 1)
                replaced = 1
            elif occurrence == 0:
                # Replace ALL occurrences
                updated = existing.replace(patch, content)
                replaced = count
            else:
                # Replace the Nth occurrence (1-based)
                if occurrence > count:
                    return {
                        "error": True,
                        "message": (
                            f"Requested occurrence {occurrence} but only "
                            f"{count} occurrence(s) found in {path_str}."
                        ),
                    }
                # Walk through occurrences to find the Nth one
                updated = existing
                start = 0
                for i in range(occurrence):
                    idx = updated.index(patch, start)
                    if i == occurrence - 1:
                        updated = updated[:idx] + content + updated[idx + len(patch):]
                        break
                    start = idx + len(patch)
                replaced = 1

            # read_text() gave universal newlines; keep the file's own endings.
            from app.utils.diff_utils.file_ops.file_handlers import write_preserving_line_endings
            write_preserving_line_endings(str(resolved), updated)
            # Off the loop: this reads and rewrites the conversation's record
            # and measures its files.
            _auto = await asyncio.to_thread(
                _record_auto_context, resolved, project_root, existing)

            label = (
                f"replaced {replaced} of {count} occurrence(s)"
                if count > 1 else
                f"replaced 1 of 1 occurrence(s)"
            )
            logger.info(f"📝 FILEIO: Patched {path_str} ({label})")
            result = {
                "success": True,
                "message": f"Patched {path_str} successfully ({label})",
                "path": path_str,
                "bytes_written": len(updated.encode("utf-8")),
            }
            if _auto:
                result["auto_context"] = _auto
            try:
                region = _patch_region(existing, updated, patch, content, occurrence)
            except Exception:  # noqa: BLE001
                region = None
            if region is not None:
                hints = _lint_hints(path_str, project_root, resolved, updated, kwargs, region=region)
                if hints:
                    result["lint_hints"] = hints
            return result

        # -- Full write / create -----------------------------------------

        if create_only and exists_before:
            return {
                "error": True,
                "message": f"File already exists (create_only=true): {path_str}",
            }

        # Create parent directories (within the allowed path)
        try:
            resolved.parent.mkdir(parents=True, exist_ok=True)
        except Exception as exc:
            return {"error": True, "message": f"Cannot create directory: {exc}"}

        pre_content = None
        if exists_before:
            try:
                pre_content = resolved.read_text(encoding="utf-8")
            except Exception:
                pre_content = None   # unreadable/binary: baseline unknown
        try:
            # newline='': write the content as given, without \r\n on Windows.
            with open(resolved, "w", encoding="utf-8", newline="") as f:
                f.write(content)
        except Exception as exc:
            return {"error": True, "message": f"Write failed: {exc}"}

        _auto = await asyncio.to_thread(
            _record_auto_context, resolved, project_root, pre_content)
        size = len(content.encode("utf-8"))
        action = "Created" if not exists_before else "Updated"
        logger.info(f"📝 FILEIO: {action} {path_str} ({size:,} bytes)")
        result = {
            "success": True,
            "message": f"{action} {path_str} ({size:,} bytes)",
            "path": path_str,
            "bytes_written": size,
        }
        if _auto:
            result["auto_context"] = _auto
        hints = _lint_hints(path_str, project_root, resolved, content, kwargs)
        if hints:
            result["lint_hints"] = hints
        return result


# ---------------------------------------------------------------------------
# Tool: file_list
# ---------------------------------------------------------------------------

class FileListInput(BaseModel):
    """Input schema for file_list."""
    path: str = Field(
        ".",
        description=(
            "Relative directory path from the project root.  "
            "Defaults to '.' (project root)."
        ),
    )
    pattern: Optional[str] = Field(
        None,
        description=(
            "Glob pattern to filter entries (e.g. '*.md', '**/*.yaml').  "
            "Omit to list all immediate entries."
        ),
    )
    max_entries: int = Field(
        200,
        description="Maximum number of entries to return.",
    )


class FileListTool(BaseMCPTool):
    """List directory contents within the project."""

    name: str = "file_list"
    description: str = (
        "List files and directories relative to the project root.  "
        "Supports glob patterns for filtering (e.g. 'design/*.md').  "
        "Use this to discover existing state-tracking or design files "
        "before reading or writing them."
    )
    InputSchema = FileListInput

    async def execute(self, **kwargs) -> Dict[str, Any]:
        project_root = _get_project_root(kwargs)
        path_str: str = kwargs.get("path", ".")
        pattern: Optional[str] = kwargs.get("pattern")
        max_entries: int = kwargs.get("max_entries", 200)

        # CWE-22 (PenPal #86): `path` is containment-checked by
        # _resolve_and_validate, but `pattern` is passed straight to
        # Path.glob(), which traverses `..` on Python < 3.13 — so a pattern
        # like "../../../etc/*" escapes the validated base, and the result
        # loop's symlink-recovery fallback then surfaces the out-of-tree
        # entries (name + size) as an enumeration oracle. Reject any `..`
        # path *component* in the pattern (split on both separators so it's
        # platform-independent; a filename such as "a..b" is not a component
        # and is left alone).
        if pattern and ".." in re.split(r"[/\\]", pattern):
            return {"error": True,
                    "message": "glob pattern may not contain '..' path segments"}

        try:
            resolved = await _validate_readable_async(path_str, project_root)
        except ValueError as e:
            return {"error": True, "message": str(e)}

        if not resolved.exists():
            return {"error": True, "message": f"Directory not found: {path_str}"}
        if not resolved.is_dir():
            return {"error": True, "message": f"Not a directory: {path_str}"}

        try:
            if pattern:
                entries = sorted(resolved.glob(pattern))
            else:
                entries = sorted(resolved.iterdir())
        except Exception as exc:
            return {"error": True, "message": f"Cannot list {path_str}: {exc}"}

        # Filter hidden files and format output
        results: List[str] = []
        base = Path(project_root).resolve()
        truncated = False

        for entry in entries:
            if entry.name.startswith("."):
                continue
            try:
                rel = entry.relative_to(base)
            except ValueError:
                # entry isn't under the project root at all — this happens
                # when the listed directory is itself reached via a symlink
                # that points outside the project (e.g. public -> ziya
                # checkout). The containment check in _resolve_and_validate
                # already authorized this via the symlink; express the
                # entry relative to the resolved listing dir instead of
                # dropping it, so it isn't silently hidden from results.
                try:
                    rel = Path(path_str) / entry.relative_to(resolved)
                except ValueError:
                    rel = entry.name

            if entry.is_dir():
                results.append(f"  {rel}/")
            else:
                try:
                    size = entry.stat().st_size
                    results.append(f"  {rel}  ({size:,} bytes)")
                except OSError:
                    results.append(f"  {rel}")

            if len(results) >= max_entries:
                truncated = True
                break

        header = f"Contents of {path_str}/"
        if pattern:
            header += f"  (pattern: {pattern})"
        header += f"  [{len(results)} entries"
        if truncated:
            header += f", truncated at {max_entries}"
        header += "]"

        listing = (
            header + "\n" + "\n".join(results)
            if results
            else header + "\n  (empty)"
        )

        return {"content": listing}
