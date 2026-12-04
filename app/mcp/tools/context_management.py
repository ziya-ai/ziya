r"""
Builtin MCP tools for model-driven context management.

Lets the model add/remove/list files in the current chat's
\`additionalFiles\` so it can curate its own context across turns.
This complements user-controlled context: the user pins files via the
file tree; the model can pin more via these tools when it realises it
needs them.

Lifecycle:
  - \`context_add_file\`: validates the path, persists it to the chat's
    \`additionalFiles\` (server-side), tags it with a sentinel
    \`_modelAddedFiles\` list for removal-scope enforcement, AND
    immediately reads the file's content into the tool result so the
    model sees it on this turn.  On subsequent turns the file is picked
    up by \`build_messages_for_streaming\`, which unions the chat
    record's \`additionalFiles\` into the user-pinned \`files\` for every
    caller (web, CLI, delegates) — see app/utils/chat_context_files.py.
    A file over the project's \`contextManagement.auto_add_token_limit\`
    is refused here rather than stored, because a stored file is re-sent
    on every following turn; the refusal tells the model to read the
    relevant part instead.  The user's own file-tree selections are
    never subject to that limit.
  - \`context_remove_file\`: removes a file whoever put it there.  A file
    on the chat record leaves \`additionalFiles\`.  A file selected in the
    window's file tree cannot be unchecked from here, so it is recorded
    in \`_modelRemovedFiles\` and the prompt builder leaves it out (see
    app/utils/chat_context_files.py); the window unchecks it too.
  - \`context_list_files\`: returns the files a turn is built from: the
    chat record's \`additionalFiles\` and the window's selection, with
    owner and approximate size.

Frontend live-sync:
  The frontend's SSE handler watches for \`tool_display\` events with
  these tool names and dispatches the existing \`syncContextFromBackend\`
  CustomEvent — same mechanism used by the diff-validation context-add
  flow.  No new SSE event type is introduced.
"""

import errno
import os
import stat
from pathlib import Path
from typing import Any, Dict, Optional

from pydantic import BaseModel, Field

from app.mcp.tools.base import BaseMCPTool
from app.mcp.tools.fileio import _resolve_and_validate, _get_all_readable_prefixes
from app.utils.logging_utils import logger


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

# Sentinel field on the chat record naming files the *model* added via
# context_add_file (vs files the user pinned via the file tree).  Used
# only for removal-scope enforcement; not surfaced to the frontend
# beyond what context_list_files returns.
_OWNERSHIP_FIELD = "_modelAddedFiles"

# Maximum file size we'll inject ephemerally on add.  Larger files still
# get added to the chat's context (so next turn's pipeline picks them
# up), but the immediate inline content is truncated with a notice.
_MAX_INLINE_BYTES = 64 * 1024


def _resolve_chat_for_request(_kwargs: Dict[str, Any]) -> Dict[str, Any]:
    """
    Resolve the chat record for the current streaming request.

    Returns a dict with ok=True plus chat handles, or ok=False plus an
    error message.  Walks: ContextVar conversation_id → request-scoped
    project_root → ProjectStorage.get_by_path → ChatStorage(project_dir).

    Both the project and chat lookups self-heal by auto-vivifying a
    minimal record rather than failing outright:

    - CLI sessions never call the web app's project-registration flow,
      so ``ProjectStorage.get_by_path`` legitimately misses on a path
      that is nonetheless a perfectly valid project root.
      ``ProjectStorage.create()`` is idempotent by path (returns the
      existing record if one is found), so calling it unconditionally
      here is safe for the web path too.
    - CLI conversation ids (``cli_<timestamp>_<pid>``) and brand-new
      web conversations that haven't synced yet are never persisted
      via ``ChatStorage.create()`` before a tool call can reach them,
      so the chat file legitimately doesn't exist yet.  We create it
      at the exact ``conversation_id`` the caller is already using
      (not a fresh uuid — that would silently start a second,
      invisible chat record next turn) so every subsequent call in
      this conversation resolves to the same file.
    """
    import time as _time

    from app.context import get_conversation_id_or_none, get_project_root_or_none
    from app.storage.projects import ProjectStorage
    from app.storage.chats import ChatStorage
    from app.models.project import ProjectCreate
    from app.utils.paths import get_ziya_home, get_project_dir

    conversation_id = get_conversation_id_or_none()
    if not conversation_id:
        return {"ok": False,
                "error": ("This tool only works inside a chat session — no "
                          "conversation_id is set in the current request "
                          "context.")}

    project_root = get_project_root_or_none() or os.environ.get("ZIYA_USER_CODEBASE_DIR")
    if not project_root:
        return {"ok": False,
                "error": "Cannot determine project root for the current request."}

    ziya_home = get_ziya_home()
    project_storage = ProjectStorage(ziya_home)
    project = project_storage.get_by_path(project_root)
    if not project:
        try:
            project = project_storage.create(ProjectCreate(path=project_root))
        except Exception as e:
            logger.error(f"context tools: auto-register project failed for "
                         f"{project_root}: {e}")
            return {"ok": False,
                    "error": f"Could not register project for path: {project_root}"}

    # Look past this project first: a global conversation shown here is
    # stored in its own project, and auto-vivifying a record here for it
    # created an empty same-id shadow (no projectId) and pointed chat_index
    # at it.  That shadow is what the 2026-10-02 handoff ran against.
    from app.utils.chat_home import resolve_chat_home
    home = resolve_chat_home(project.id, get_project_dir(project.id), conversation_id)
    if home is not None:
        _home_pid, storage, chat_data = home
    else:
        storage, chat_data = ChatStorage(get_project_dir(project.id)), None
    chat_file = storage._chat_file(conversation_id)
    if not chat_data:
        # Auto-vivify a minimal chat record at this exact id.  This is the
        # normal path for CLI sessions (which never call ChatStorage.create()
        # up front) and for a brand-new web conversation whose first sync
        # hasn't landed yet — neither is an error condition.
        now = int(_time.time() * 1000)
        # The placeholder must match the frontend string EXACTLY (capital C).
        # This record is written with a fresh _version, so it can win the
        # server-vs-local merge; a differently-cased placeholder is not
        # recognised by PLACEHOLDER_TITLES and overwrites the real title.
        chat_data = {
            "id": conversation_id,
            "title": "CLI session" if conversation_id.startswith("cli_") else "New Conversation",
            "groupId": None,
            "contextIds": [],
            "skillIds": [],
            "additionalFiles": [],
            "additionalPrompt": None,
            "messages": [],
            "createdAt": now,
            "lastActiveAt": now,
            "_version": now,
        }
        try:
            # Under the record lock, and only if it is still absent: a sync
            # or a tool call running beside this one may have created the
            # record since the lookup above, and this empty one would
            # replace what that writer stored.
            from app.utils.chat_message_ops import chat_record_lock
            with chat_record_lock(storage):
                existing = storage._read_json(chat_file)
                if existing:
                    chat_data = existing
                else:
                    storage._write_json(chat_file, chat_data)
            logger.info(f"context tools: auto-vivified chat record "
                        f"{conversation_id[:8]} in project {project.name}")
            # ChatStorage.create() also registers new chats in the
            # cross-project chat_index (app/storage/chat_index.py),
            # which app/api/chats.py's bulk-get endpoint uses to resolve
            # chat IDs across projects without scanning every project's
            # chats dir. Mirror that registration here — otherwise this
            # auto-vivified chat is present on disk but invisible to
            # that cross-project index lookup.
            try:
                from app.storage import chat_index
                chat_index.on_chat_written(conversation_id, project.id)
            except Exception as e:
                logger.debug(f"context tools: chat_index update skipped: {e}")
        except Exception as e:
            logger.error(f"context tools: auto-vivify chat failed for "
                         f"{conversation_id[:8]}: {e}")
            return {"ok": False,
                    "error": (f"Could not create a chat record for "
                              f"{conversation_id[:8]} in project "
                              f"{project.name}: {e}")}

    return {
        "ok": True,
        "project_id": project.id,
        "project_root": project_root,
        "chat_id": conversation_id,
        "chat_data": chat_data,
        "storage": storage,
        "chat_file": chat_file,
    }


def _validate_relative_path(path_str: str, project_root: str) -> Path:
    """
    Resolve 'path_str' relative to the project root with traversal
    rejection.  Permits absolute paths under the shared read-allowlist
    (safe-write paths, active task-granted paths, and user-approved
    external paths) — see ``_get_all_readable_prefixes``.
    """
    return _resolve_and_validate(
        path_str,
        project_root,
        allowed_absolute_prefixes=_get_all_readable_prefixes(),
    )


def _open_no_follow(path: Path) -> int:
    """Open *path* read-only, refusing a symlink as the final component.

    POSIX does this with O_NOFOLLOW.  Windows has no such flag, so the
    path is lstat()ed first and the opened file must be that same file
    (same volume and file index): a symlink swapped in between the two
    calls is refused too.
    """
    if hasattr(os, "O_NOFOLLOW"):
        return os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
    before = os.lstat(path)
    if stat.S_ISLNK(before.st_mode):
        raise OSError(errno.ELOOP, "final component is a symlink", str(path))
    fd = os.open(path, os.O_RDONLY)
    opened = os.fstat(fd)
    if (opened.st_dev, opened.st_ino) != (before.st_dev, before.st_ino):
        os.close(fd)
        raise OSError(errno.ELOOP, "file changed while opening", str(path))
    return fd


# ---------------------------------------------------------------------------
# Tool: context_add_file
# ---------------------------------------------------------------------------

class ContextAddFileInput(BaseModel):
    """Input schema for context_add_file."""
    path: str = Field(
        ...,
        description=("Project-relative path to a file to add to the "
                     "current conversation's persistent context.  The "
                     "file content is also returned inline in this "
                     "tool's result so you can see it immediately."),
    )


class ContextAddFileTool(BaseMCPTool):
    """Add a file to the current chat's persistent context."""

    name: str = "context_add_file"
    description: str = (
        "Add a file to the CURRENT conversation's persistent context.  "
        "The file is saved on the chat record, so it remains in context "
        "on every subsequent turn until you remove it.  The file's "
        "current content is also returned inline in this tool's result "
        "for immediate use this turn.  "
        "Use this when you realise mid-conversation that you need a "
        "file you didn't initially have access to.  Remove it with "
        "context_remove_file when it is no longer needed."
    )
    InputSchema = ContextAddFileInput

    async def execute(self, **kwargs) -> Dict[str, Any]:
        ctx = _resolve_chat_for_request(kwargs)
        if not ctx["ok"]:
            return {"error": True, "message": ctx["error"]}

        path_str: str = kwargs.get("path", "").strip()
        if not path_str:
            return {"error": True, "message": "path must not be empty"}

        try:
            resolved = _validate_relative_path(path_str, ctx["project_root"])
        except ValueError as e:
            return {"error": True, "message": str(e)}

        if not resolved.exists():
            return {"error": True,
                    "message": f"File not found: {path_str}"}
        if not resolved.is_file():
            return {"error": True,
                    "message": f"Not a regular file: {path_str}"}

        # Normalise: store the project-relative form when possible.
        try:
            rel_path = resolved.relative_to(Path(ctx["project_root"]).resolve()).as_posix()
        except ValueError:
            # Absolute path under safe-write prefix; keep original string.
            rel_path = path_str

        # Per-file token limit, enforced BEFORE persisting.  Files pinned
        # here are re-read into the prompt on every subsequent turn (see
        # build_messages_for_streaming), so an oversized file added once
        # would cost its tokens indefinitely until explicitly removed.
        # Rejecting at write time keeps it out of the store entirely
        # rather than relying on a read-time filter, and the refusal is
        # explained so the model can fall back to a targeted read.
        #
        # The user's own file-tree selections are never subject to this —
        # a deliberate manual choice to include a huge file is honoured.
        try:
            from app.utils.chat_context_files import (
                exceeds_auto_add_limit, resolve_auto_add_token_limit,
            )
            _limit = resolve_auto_add_token_limit(ctx["project_root"])
            _over, _tokens = exceeds_auto_add_limit(str(resolved), _limit)
        except Exception as e:
            logger.debug(f"context_add_file: limit check skipped: {e}")
            _over, _tokens, _limit = False, 0, 0
        if _over:
            logger.info(f"context_add_file: refused {rel_path} "
                        f"(~{_tokens} tokens > limit {_limit})")
            return {
                "error": True,
                "limit_exceeded": True,
                "path": rel_path,
                "estimated_tokens": _tokens,
                "token_limit": _limit,
                "message": (
                    f"'{rel_path}' is ~{_tokens} tokens, over this project's "
                    f"{_limit}-token per-file context limit, so it was NOT "
                    f"added. It would cost those tokens on every following "
                    f"turn. Read the part you need instead (file_read with "
                    f"offset/max_lines, or a targeted search), or ask the "
                    f"user to pin the file manually if the whole file is "
                    f"genuinely required."
                ),
            }

        # The record is changed as it is on disk now, under the record lock.
        # ctx["chat_data"] was read when this call started; writing that copy
        # back undid whatever another writer had stored since (a message
        # posted to this conversation, a file a write in the same turn
        # added).  edit_record also moves _version past the copy a sibling
        # tab holds, so that copy does not replace this on the next sync.
        from app.utils.chat_context_files import clear_context_exclusion
        from app.utils.chat_message_ops import edit_record
        already: list = []

        def _add(record: Dict[str, Any]) -> bool:
            additional = list(record.get("additionalFiles") or [])
            if rel_path in additional:
                already.append(rel_path)
                return False
            owned = list(record.get(_OWNERSHIP_FIELD) or [])
            additional.append(rel_path)
            if rel_path not in owned:
                owned.append(rel_path)
            record["additionalFiles"] = additional
            record[_OWNERSHIP_FIELD] = owned
            # Adding a file back ends an earlier context_remove_file of it.
            clear_context_exclusion(record, rel_path)
            return True

        try:
            saved = edit_record(ctx["storage"], ctx["chat_file"], _add)
        except Exception as e:
            logger.error(f"context_add_file: persist failed: {e}")
            return {"error": True,
                    "message": f"Could not persist context update: {e}"}
        if already:
            return {
                "success": True,
                "already_in_context": True,
                "path": rel_path,
                "message": (f"File '{rel_path}' is already in the "
                            f"conversation context."),
            }
        if saved is None:
            return {"error": True,
                    "message": ("Could not persist context update: the "
                                "conversation's record no longer exists.")}

        # Ephemeral content injection — read the file and include its
        # text in the result so the model can use it this turn.
        inline_content: Optional[str] = None
        truncated = False
        size_bytes = 0
        try:
            # CWE-367 (PenPal #89): open the final component with O_NOFOLLOW and
            # read through the resulting fd, so the check and the read operate on
            # the exact same inode. `resolved` is already fully .resolve()'d by
            # _resolve_and_validate (legitimate symlinks — e.g. an in-project
            # `public -> checkout` link — are dereferenced to their real target
            # at validation), so O_NOFOLLOW only rejects a symlink swapped into
            # the final component AFTER validation — exactly the TOCTOU a
            # same-user process could race into the _write_json window above to
            # pull an out-of-scope file's contents into model context. fstat on
            # the open fd is immune to concurrent path manipulation.
            try:
                fd = _open_no_follow(resolved)
            except OSError as oe:
                # ELOOP: final component is (now) a symlink — reject the read.
                logger.warning(
                    f"context_add_file: refusing symlinked/changed path for "
                    f"{rel_path}: {oe}"
                )
                fd = None
            if fd is not None:
                try:
                    st = os.fstat(fd)
                    if stat.S_ISREG(st.st_mode):
                        size_bytes = st.st_size
                        truncated = size_bytes > _MAX_INLINE_BYTES
                        with os.fdopen(fd, "r", encoding="utf-8",
                                       errors="replace") as f:
                            inline_content = f.read(_MAX_INLINE_BYTES)
                        fd = None  # fdopen's context manager closed it
                finally:
                    if fd is not None:
                        try:
                            os.close(fd)
                        except OSError:
                            pass
        except Exception as e:
            logger.warning(f"context_add_file: inline read failed for {rel_path}: {e}")
            inline_content = None

        result: Dict[str, Any] = {
            "success": True,
            "path": rel_path,
            "size_bytes": size_bytes,
            "added_to_context": True,
            "message": (f"Added '{rel_path}' to conversation context "
                        f"(persists across turns until removed)."),
        }
        if inline_content is not None:
            result["content"] = inline_content
            if truncated:
                result["content_truncated"] = True
                result["content_note"] = (
                    f"Inline content truncated at {_MAX_INLINE_BYTES} "
                    f"bytes; full file is in context for next turn."
                )
        return result


# ---------------------------------------------------------------------------
# Tool: context_remove_file
# ---------------------------------------------------------------------------

class ContextRemoveFileInput(BaseModel):
    """Input schema for context_remove_file."""
    path: str = Field(
        ...,
        description=("Path of a file to remove from the current "
                     "conversation's context, as context_list_files "
                     "reports it."),
    )


class ContextRemoveFileTool(BaseMCPTool):
    """Remove a file from the current chat's context."""

    name: str = "context_remove_file"
    description: str = (
        "Remove a file from the CURRENT conversation's context: one you "
        "added, one added automatically because the conversation wrote "
        "it, or one the user selected in the file tree.  A file the user "
        "selected is unchecked in their file tree, where they can select "
        "it again.  The file's content was already sent this turn; it is "
        "left out from the next turn on.  Use this to free up context "
        "budget when a file is no longer needed.  context_add_file "
        "brings a removed file back."
    )
    InputSchema = ContextRemoveFileInput

    async def execute(self, **kwargs) -> Dict[str, Any]:
        ctx = _resolve_chat_for_request(kwargs)
        if not ctx["ok"]:
            return {"error": True, "message": ctx["error"]}

        path_str: str = kwargs.get("path", "").strip()
        if not path_str:
            return {"error": True, "message": "path must not be empty"}

        from app.utils.chat_context_files import (
            removal_candidates, remove_from_context,
        )
        from app.utils.chat_spawn import turn_files

        from app.utils.chat_message_ops import edit_record

        # The record's files and the window's selection for this turn,
        # applied to the record as it is on disk now (see context_add_file).
        selection = turn_files(ctx["chat_id"])
        candidates = removal_candidates(path_str, ctx["project_root"])
        outcome: Dict[str, Any] = {}

        def _remove(record: Dict[str, Any]) -> bool:
            outcome["removed"] = remove_from_context(record, selection, candidates)
            return outcome["removed"] is not None

        try:
            edit_record(ctx["storage"], ctx["chat_file"], _remove)
        except Exception as e:
            logger.error(f"context_remove_file: persist failed: {e}")
            return {"error": True,
                    "message": f"Could not persist context update: {e}"}
        removed = outcome.get("removed")
        if removed is None:
            return {"error": True,
                    "message": (f"File '{path_str}' is not in the "
                                f"conversation context.")}
        match = removed["path"]

        return {
            "success": True,
            "path": match,
            "removed_from_context": True,
            "owner": removed["owner"],
            "message": (
                f"Removed '{match}' from conversation context. Its content "
                f"was already sent this turn; it is left out from the next "
                f"turn on."
            ),
        }


# ---------------------------------------------------------------------------
# Tool: context_list_files
# ---------------------------------------------------------------------------

class ContextListFilesInput(BaseModel):
    """Input schema for context_list_files (no arguments)."""
    pass


class ContextListFilesTool(BaseMCPTool):
    """List all files currently in the chat's persistent context."""

    name: str = "context_list_files"
    description: str = (
        "List the files the CURRENT conversation's turns are built from: "
        "the files the user has selected in the file tree and the files "
        "kept on the conversation, each with its owner (user / model / "
        "auto / inherited) and approximate token size.  Also lists selected "
        "files you removed, and handles: files within reach but not in "
        "context (set aside to fit the window, or held by the conversation "
        "that started this one).  Use it to see what is in context before adding "
        "more, or to choose what to remove with context_remove_file."
    )
    InputSchema = ContextListFilesInput

    async def execute(self, **kwargs) -> Dict[str, Any]:
        ctx = _resolve_chat_for_request(kwargs)
        if not ctx["ok"]:
            return {"error": True, "message": ctx["error"]}

        import asyncio
        from app.utils.chat_context_files import describe_context_files
        from app.utils.chat_spawn import turn_files

        chat_data = ctx["chat_data"]
        tracked = chat_data.get("_autoTrackedFiles") or {}
        if not isinstance(tracked, dict):
            tracked = {}
        # Off the event loop: sizes every listed file.
        view = await asyncio.to_thread(
            describe_context_files, chat_data, turn_files(ctx["chat_id"]),
            ctx["project_root"])
        files = view["files"]

        return {
            "success": True,
            "count": len(files),
            "files": files,
            "tokens": view["tokens"],
            # Selected in the file tree, removed by the model: not sent.
            "removed": view["removed"],
            # Within reach, not in context (app/utils/context_budget.py).
            # file_read reads one; context_add_file puts it back.
            "handles": view.get("handles", []),
            # Written by this conversation but too large to include; their
            # content is not in context (app/utils/auto_context.py).
            "tracked": [
                {"path": p, "tokens": (e or {}).get("tokens"),
                 "last_written_at": (e or {}).get("last_written_at")}
                for p, e in sorted(tracked.items())
            ],
            "message": (f"{len(files)} file(s) in current conversation "
                        f"context."),
        }
