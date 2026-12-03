"""
Resolve a conversation's model-pinned context files (``additionalFiles``).

Background
----------
Two independent channels feed a turn's file context:

  * the user pins files in the file tree; those arrive on the request as
    ``files`` (from the frontend's ``checkedKeys``, or ``resolve_files``
    in the CLI);
  * the model pins files via the ``context_add_file`` MCP tool, which
    persists them to the chat record's ``additionalFiles``.

Only the first channel was ever read at prompt-build time.  The chat
record was written, round-tripped through ``ChatSummary``, and shipped to
the client on every list, but nothing merged it into the prompt — so
``context_add_file``'s persistence was inert (its ephemeral inline read
was the only delivery), ``context_remove_file`` removed entries that
never contributed, and ``context_list_files`` reported files as "in
context" when they were not.

This module supplies the missing read.  It is deliberately separate from
``app.server`` so the resolution logic can be tested without standing up
the FastAPI app, and it never raises: a failure to resolve degrades to
"no additional files", which is the pre-existing behaviour.

Path form
---------
``context_add_file`` stores the project-relative path when the file is
under the project root, and an absolute path otherwise (a safe-write or
approved-external location).  ``files`` uses the same convention, so the
values are union-compatible as stored and need no rewriting here.
"""

import os
from typing import Any, Dict, List, Optional, Tuple

from app.utils.logging_utils import logger


def get_model_pinned_files(conversation_id: Optional[str]) -> List[str]:
    """
    Return the ``additionalFiles`` recorded on ``conversation_id``.

    Returns an empty list — never raises — when the conversation, project
    or chat record cannot be resolved.  A missing chat record is normal:
    a brand-new conversation has nothing persisted yet.
    """
    if not conversation_id:
        return []
    try:
        from app.context import get_project_root_or_none
        from app.storage.chats import ChatStorage
        from app.storage.projects import ProjectStorage
        from app.utils.paths import get_project_dir, get_ziya_home
    except ImportError:
        return []

    try:
        project_root = (get_project_root_or_none()
                        or os.environ.get("ZIYA_USER_CODEBASE_DIR"))
        if not project_root:
            return []

        project = ProjectStorage(get_ziya_home()).get_by_path(project_root)
        if not project:
            # Unregistered root: nothing could have been persisted against
            # it.  Do NOT auto-register here — this is a read path, and
            # creating a project as a side effect of building a prompt
            # would be a surprising write.
            return []

        storage = ChatStorage(get_project_dir(project.id))
        chat_data = storage._read_json(storage._chat_file(conversation_id))
        if not chat_data:
            return []

        additional = chat_data.get("additionalFiles")
        if not isinstance(additional, list):
            # Hand-edited or corrupt record; treat as empty rather than
            # letting a bad type propagate into the prompt builder.
            return []
        return [p for p in additional if isinstance(p, str) and p]
    except Exception as e:
        logger.debug(f"get_model_pinned_files({conversation_id}): {e}")
        return []


def merge_context_files(
    user_files: Optional[List[str]],
    model_files: Optional[List[str]],
) -> Tuple[List[str], List[str]]:
    """
    Union user-pinned and model-pinned files, preserving order.

    Returns ``(merged, added)`` where ``added`` is the subset of
    ``model_files`` not already present in ``user_files`` — useful for
    logging what the model contributed to this turn.

    User files come first and keep their original order, so an existing
    prompt's file ordering is unchanged when the model has pinned
    nothing.  Duplicates within either list are collapsed.
    """
    merged: List[str] = []
    seen = set()
    for path in (user_files or []):
        if isinstance(path, str) and path and path not in seen:
            seen.add(path)
            merged.append(path)

    added: List[str] = []
    for path in (model_files or []):
        if isinstance(path, str) and path and path not in seen:
            seen.add(path)
            merged.append(path)
            added.append(path)

    return merged, added


def files_for_turn(
    conversation_id: Optional[str], files: Optional[List[str]],
) -> Tuple[List[str], List[str], List[str]]:
    """The files a turn of ``conversation_id`` sends, given the window's
    selection: ``(files, from_record, dropped)``.

    The selection without the files the model removed, then the chat
    record's ``additionalFiles`` it does not already hold.  This is the
    rule ``build_messages_for_streaming`` applies; the context estimate
    (POST /api/context-estimate) uses it so the token bar prices what is
    sent, not only what the tab has checked.  Read-only; never raises.
    """
    selection = [p for p in (files or []) if isinstance(p, str) and p]
    if not conversation_id:
        return selection, [], []
    kept, dropped = apply_context_exclusions(
        selection, get_context_exclusions(conversation_id))
    merged, from_record = merge_context_files(
        kept, get_model_pinned_files(conversation_id))
    return merged, from_record, dropped


def resolve_auto_add_token_limit(project_root: Optional[str] = None) -> int:
    """
    Read the project's ``contextManagement.auto_add_token_limit``.

    Falls back to the model default (12500) when the project or setting
    is absent.  A value <= 0 disables the limit, matching the frontend's
    ``filterByAutoAddTokenLimit`` contract.
    """
    from app.models.project import ContextManagementSettings
    default = ContextManagementSettings().auto_add_token_limit
    try:
        from app.context import get_project_root_or_none
        from app.storage.projects import ProjectStorage
        from app.utils.paths import get_ziya_home

        root = (project_root or get_project_root_or_none()
                or os.environ.get("ZIYA_USER_CODEBASE_DIR"))
        if not root:
            return default
        project = ProjectStorage(get_ziya_home()).get_by_path(root)
        if not project or not project.settings:
            return default
        cm = project.settings.contextManagement
        if cm is None or cm.auto_add_token_limit is None:
            return default
        return int(cm.auto_add_token_limit)
    except Exception as e:
        logger.debug(f"resolve_auto_add_token_limit: {e}")
        return default


def resolve_auto_add_aggregate_budget(project_root: Optional[str] = None) -> int:
    """
    Read the project's ``contextManagement.auto_add_aggregate_budget``: the
    running total allowed across all automatically added files of one
    conversation.  Falls back to the model default; <= 0 disables it.
    """
    from app.models.project import ContextManagementSettings
    default = ContextManagementSettings().auto_add_aggregate_budget
    try:
        from app.context import get_project_root_or_none
        from app.storage.projects import ProjectStorage
        from app.utils.paths import get_ziya_home

        root = (project_root or get_project_root_or_none()
                or os.environ.get("ZIYA_USER_CODEBASE_DIR"))
        if not root:
            return default
        project = ProjectStorage(get_ziya_home()).get_by_path(root)
        if not project or not project.settings:
            return default
        cm = project.settings.contextManagement
        if cm is None or cm.auto_add_aggregate_budget is None:
            return default
        return int(cm.auto_add_aggregate_budget)
    except Exception as e:
        logger.debug(f"resolve_auto_add_aggregate_budget: {e}")
        return default


def estimate_file_tokens(abs_path: str) -> int:
    """
    Best-effort token estimate for a single file.

    Returns 0 when the size cannot be determined.  Callers must treat 0
    as "unknown" and NOT block on it — the frontend's limit filter makes
    the same guarantee, so an unmeasurable file is never rejected.
    """
    try:
        from app.utils.directory_util import estimate_tokens_fast
        tokens = estimate_tokens_fast(abs_path)
        # -1 is the tool-backed-file sentinel; not a real size.
        return tokens if isinstance(tokens, int) and tokens > 0 else 0
    except Exception as e:
        logger.debug(f"estimate_file_tokens({abs_path}): {e}")
        return 0


def exceeds_auto_add_limit(abs_path: str, limit: int) -> Tuple[bool, int]:
    """
    Report whether ``abs_path`` is over ``limit`` tokens.

    Returns ``(exceeds, tokens)``.  ``limit <= 0`` disables the check.
    An unknown size (0) never exceeds — consistent with the frontend.
    """
    if not isinstance(limit, int) or limit <= 0:
        return False, 0
    tokens = estimate_file_tokens(abs_path)
    if tokens <= 0:
        return False, tokens
    return tokens > limit, tokens


# ---------------------------------------------------------------------------
# Files the model removed from the window's selection
# ---------------------------------------------------------------------------
#
# The file-tree selection belongs to the browser tab and arrives with every
# turn the tab sends.  ``context_remove_file`` cannot edit it from the server,
# so a removal of a selected file is recorded on the chat record and the
# prompt builder leaves that file out of the selection for this conversation.
#
# The tab showing the conversation also unchecks the file.  Once a turn
# arrives without it, the exclusion has been honoured and is forgotten
# (``reconcile_context_exclusions``), so the user checking the file again
# brings it back.  A tab that is not showing the conversation, and the CLI,
# keep sending the file; for them the exclusion stays until the model adds
# the file back with ``context_add_file``.

EXCLUDED_FIELD = "_modelRemovedFiles"


def _open_record(conversation_id: Optional[str], project_root: Optional[str]):
    """(storage, chat_file, chat_data) for an existing record, else None."""
    if not conversation_id:
        return None
    from app.context import get_project_root_or_none
    from app.utils.auto_context import _open_chat
    root = (project_root or get_project_root_or_none()
            or os.environ.get("ZIYA_USER_CODEBASE_DIR"))
    if not root:
        return None
    return _open_chat(conversation_id, root)


def get_context_exclusions(conversation_id: Optional[str],
                           project_root: Optional[str] = None) -> List[str]:
    """Selected files the model removed from this conversation.  Never raises."""
    try:
        opened = _open_record(conversation_id, project_root)
        if opened is None:
            return []
        excluded = opened[2].get(EXCLUDED_FIELD)
        if not isinstance(excluded, list):
            return []
        return [p for p in excluded if isinstance(p, str) and p]
    except Exception as e:
        logger.debug(f"get_context_exclusions({conversation_id}): {e}")
        return []


def apply_context_exclusions(
    files: Optional[List[str]], excluded: Optional[List[str]],
) -> Tuple[List[str], List[str]]:
    """``(kept, dropped)``: the selection without the excluded paths."""
    out = set(excluded or [])
    kept: List[str] = []
    dropped: List[str] = []
    for path in (files or []):
        (dropped if path in out else kept).append(path)
    return kept, dropped


def reconcile_context_exclusions(
    conversation_id: Optional[str], request_files: Optional[List[str]],
    project_root: Optional[str] = None,
) -> List[str]:
    """Forget exclusions for files the window no longer sends.

    Called once per turn a window sends, with that turn's selection.  Returns
    the paths forgotten.  Not for server-started turns: they carry no
    selection, so an empty list there says nothing about the window.
    Never raises.
    """
    try:
        opened = _open_record(conversation_id, project_root)
        if opened is None:
            return []
        storage, chat_file, chat = opened
        excluded = chat.get(EXCLUDED_FIELD)
        if not isinstance(excluded, list) or not excluded:
            return []
        sent = set(p for p in (request_files or []) if isinstance(p, str))
        keep = [p for p in excluded if p in sent]
        cleared = [p for p in excluded if p not in sent]
        if not cleared:
            return []
        # This one field, onto the record as it is now: the window is
        # pushing the turn's message while this runs.
        from app.utils.chat_message_ops import record_fields, save_changed_fields
        before = record_fields(chat)
        chat[EXCLUDED_FIELD] = keep
        save_changed_fields(storage, chat_file, chat, before)
        logger.info(f"📎 MODEL_CONTEXT: {len(cleared)} removed file(s) no longer "
                    f"selected in the window; exclusion forgotten: {cleared}")
        return cleared
    except Exception as e:
        logger.warning(f"reconcile_context_exclusions({conversation_id}): {e}")
        return []


# ---------------------------------------------------------------------------
# What the context tools show and change
# ---------------------------------------------------------------------------
#
# A turn's files come from two places: the window's selection (sent with the
# turn; ``chat_spawn.turn_files`` keeps the last one per conversation) and
# the chat record's ``additionalFiles``.  The helpers below work on a chat
# record dict and a selection list; the tools in
# app/mcp/tools/context_management.py load and save the record.

_MODEL_OWNER_FIELD = "_modelAddedFiles"
_AUTO_OWNER_FIELD = "_autoAddedFiles"


def file_owner(chat: Dict[str, Any], path: str) -> str:
    """'model' (context_add_file), 'auto' (the conversation wrote it),
    'inherited' (copied from the parent at spawn) or 'user'."""
    from app.utils.context_budget import system_owner
    return system_owner(chat, path) or "user"


def removal_candidates(path_str: str, project_root: Optional[str]) -> List[str]:
    """Spellings of ``path_str`` a stored context path may have."""
    out = [path_str]
    if path_str.startswith("./"):
        out.append(path_str[2:])
    try:
        if project_root:
            root = os.path.realpath(project_root)
            target = os.path.realpath(
                path_str if os.path.isabs(path_str) else os.path.join(root, path_str))
            if target.startswith(root + os.sep):
                out.append(os.path.relpath(target, root).replace(os.sep, "/"))
    except (OSError, TypeError, ValueError):
        pass
    seen: List[str] = []
    for p in out:
        if p and p not in seen:
            seen.append(p)
    return seen


def _exclusions(chat: Dict[str, Any]) -> List[str]:
    excluded = chat.get(EXCLUDED_FIELD)
    return [p for p in excluded if isinstance(p, str) and p] if isinstance(excluded, list) else []


def remove_from_context(chat: Dict[str, Any], selection: Optional[List[str]],
                        candidates: List[str]) -> Optional[Dict[str, Any]]:
    """Take one file out of the conversation's context, whoever put it there.

    Updates ``chat`` in place: the path leaves ``additionalFiles`` and its
    owner list, and, when the window's selection holds it, joins the
    exclusion list.  Returns ``{"path", "owner", "on_record",
    "in_selection"}``, or None when no candidate is in context.
    """
    additional = [p for p in (chat.get("additionalFiles") or []) if isinstance(p, str)]
    excluded = _exclusions(chat)
    selected = [p for p in (selection or []) if isinstance(p, str) and p not in excluded]
    match = (next((c for c in candidates if c in additional), None)
             or next((c for c in candidates if c in selected), None))
    if match is None:
        # A file held as a handle (app/utils/context_budget.py): not in
        # context, but listed to the model every turn until removed.
        from app.utils.context_budget import HANDLES_FIELD, forget
        handles = chat.get(HANDLES_FIELD) if isinstance(chat.get(HANDLES_FIELD), dict) else {}
        held = next((c for c in candidates if c in handles), None)
        if held is None:
            return None
        owner = (handles[held] or {}).get("owner") or "inherited"
        forget(chat, held)
        return {"path": held, "owner": owner, "on_record": False,
                "in_selection": False, "handle": True}
    owner = file_owner(chat, match)
    on_record = match in additional
    in_selection = match in selected
    if on_record:
        chat["additionalFiles"] = [p for p in additional if p != match]
    for field in (_MODEL_OWNER_FIELD, _AUTO_OWNER_FIELD):
        chat[field] = [p for p in (chat.get(field) or []) if p != match]
    if in_selection:
        chat[EXCLUDED_FIELD] = excluded + [match]
    from app.utils.context_budget import forget
    forget(chat, match)
    # Also off the conversation's stored selection, so a turn no window
    # sends leaves it out too (app/utils/conversation_selection.py).
    if isinstance(chat.get("_selectedFiles"), list):
        chat["_selectedFiles"] = [p for p in chat["_selectedFiles"] if p != match]
    return {"path": match, "owner": owner, "on_record": on_record,
            "in_selection": in_selection}


def clear_context_exclusion(chat: Dict[str, Any], path: str) -> bool:
    """Drop ``path`` from the exclusion list (the model added it back)."""
    excluded = _exclusions(chat)
    if path not in excluded:
        return False
    chat[EXCLUDED_FIELD] = [p for p in excluded if p != path]
    return True


def _context_file_tokens(path: str, project_root: Optional[str]) -> int:
    try:
        from app.utils.file_utils import resolve_external_path
        return max(0, estimate_file_tokens(resolve_external_path(path, project_root or "")))
    except Exception:
        return 0


def _is_directory(path: str, project_root: Optional[str]) -> bool:
    try:
        from app.utils.file_utils import resolve_external_path
        return os.path.isdir(resolve_external_path(path, project_root or ""))
    except Exception:
        return False


def describe_context_files(chat: Dict[str, Any], selection: Optional[List[str]],
                           project_root: Optional[str]) -> Dict[str, Any]:
    """The files a turn of this conversation is built from.

    ``files``: record files first (``source: "conversation"``), then the
    window's selection (``source: "selection"``, owner ``user``), each once,
    with an approximate token size (0 = unknown).  Folders in the selection
    are left out: only files are sent.  ``removed``: selected files the
    model removed, which are not sent.
    """
    additional = [p for p in (chat.get("additionalFiles") or []) if isinstance(p, str) and p]
    excluded = _exclusions(chat)
    files: List[Dict[str, Any]] = []
    seen = set()
    for p in additional:
        if p in seen:
            continue
        seen.add(p)
        files.append({"path": p, "owner": file_owner(chat, p), "source": "conversation",
                      "removable": True, "tokens": _context_file_tokens(p, project_root)})
    for p in (selection or []):
        if not isinstance(p, str) or not p or p in seen or p in excluded:
            continue
        seen.add(p)
        if _is_directory(p, project_root):
            continue
        files.append({"path": p, "owner": "user", "source": "selection",
                      "removable": True, "tokens": _context_file_tokens(p, project_root)})
    from app.utils.context_budget import describe_handles
    from app.utils import peer_files
    handles = describe_handles(chat)
    # Files other conversations in this one's tree wrote (peer files).
    held = seen | {h["path"] for h in handles}
    handles += [{"path": e["path"], "tokens": e.get("tokens"), "reason": "peer",
                 "written_by": e.get("title") or e.get("writer")}
                for e in peer_files.peers_for_conversation(chat, project_root, held)]
    return {"files": files, "removed": excluded,
            # Within reach, not in context: one line each in the prompt.
            "handles": handles,
            "tokens": sum(f["tokens"] for f in files)}
