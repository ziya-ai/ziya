"""The file selection belongs to the conversation
(design/context-scopes.md, step 4).

The file tree's checked files used to be one list per browser tab, sent
with every conversation that tab submitted.  What a turn was built from
therefore depended on which window sent it, and a server-started turn had
no selection at all.

``_selectedFiles`` on the chat record is the conversation's selection: the
files the user chose for it.  ``None`` (absent) means it has never been
stored; ``[]`` means the user chose nothing.

  * A window showing the conversation sends ``config.selection`` with each
    turn: ``{conversation_id, files, removed}``.  ``files`` is what its
    tree has checked, ``removed`` what the user unchecked since the window
    last told the server.  Both are stored (``store``).
  * The same window may hold an *overlay*: changes for that tab only.  It
    then sends ``{conversation_id, files: base, overlay: {add, remove}}``;
    ``base`` is stored and the overlay applies to that turn alone.
  * A window turn without ``config.selection`` (an older client, or a
    window not showing the conversation) is built from the stored
    selection, not from what that window has checked.  With nothing stored
    yet, the turn's files are adopted as the selection.
  * A server-started or background turn is built from the stored selection
    and never changes it.

What the tree shows as checked is the selection plus the files on the
record (``additionalFiles``): checked means "in this conversation's
context".  Files the system owns on the record (inherited, auto, model) and
handles are kept out of the stored selection, so they stay budgeted; an
uncheck of one removes it from the record.

Every entry point swallows its own errors and returns the request's files.
"""
from __future__ import annotations

import time
from typing import Any, Dict, Iterable, List, Optional

from app.utils.chat_message_ops import record_fields, save_changed_fields
from app.utils.logging_utils import logger

FIELD = "_selectedFiles"

# Paths a window's overlay leaves out of its current turn, by conversation.
# In memory only: an overlay belongs to one tab and one turn at a time.
_turn_overlay_removed: Dict[str, List[str]] = {}


def _strs(value: Any) -> List[str]:
    out: List[str] = []
    for p in value if isinstance(value, (list, tuple)) else []:
        if isinstance(p, str) and p and p not in out:
            out.append(p)
    return out


def get_selection(chat: Optional[Dict[str, Any]]) -> Optional[List[str]]:
    """The stored selection, or None when none was ever stored."""
    value = (chat or {}).get(FIELD)
    return _strs(value) if isinstance(value, list) else None


def _record_owners(chat: Dict[str, Any]) -> List[Dict[str, str]]:
    from app.utils.context_budget import system_owner
    return [{"path": p, "owner": system_owner(chat, p) or "user"}
            for p in _strs(chat.get("additionalFiles"))]


def _clean(chat: Dict[str, Any], files: Iterable[str]) -> List[str]:
    """``files`` without what the record owns for the system or holds as a
    handle: those are in context (or within reach) on the record's terms."""
    from app.utils.context_budget import HANDLES_FIELD
    system = {r["path"] for r in _record_owners(chat) if r["owner"] != "user"}
    handles = chat.get(HANDLES_FIELD) if isinstance(chat.get(HANDLES_FIELD), dict) else {}
    return [p for p in _strs(list(files)) if p not in system and p not in handles]


def _apply_removed(chat: Dict[str, Any], removed: Iterable[str]) -> bool:
    """The user unchecked these: off the record, whoever put them there."""
    from app.utils.chat_context_files import EXCLUDED_FIELD
    from app.utils.context_budget import (
        AUTO_OWNER_FIELD, HANDLES_FIELD, MODEL_OWNER_FIELD, forget)
    changed = False
    for p in _strs(list(removed)):
        record = _strs(chat.get("additionalFiles"))
        handles = chat.get(HANDLES_FIELD) if isinstance(chat.get(HANDLES_FIELD), dict) else {}
        excluded = _strs(chat.get(EXCLUDED_FIELD))
        if p not in record and p not in handles and p not in excluded:
            continue
        if p in record:
            chat["additionalFiles"] = [r for r in record if r != p]
        for owner_field in (MODEL_OWNER_FIELD, AUTO_OWNER_FIELD):
            if isinstance(chat.get(owner_field), list):
                chat[owner_field] = [r for r in chat[owner_field] if r != p]
        if p in excluded:
            chat[EXCLUDED_FIELD] = [r for r in excluded if r != p]
        forget(chat, p)
        changed = True
    return changed


def store(chat: Dict[str, Any], files: Iterable[str], removed: Iterable[str] = (),
          scopes: Optional[Dict[str, Any]] = None) -> bool:
    """Set the conversation's selection in ``chat``.  True when it changed.

    ``scopes`` (``context_scopes.scopes_for``): files the conversation's
    folder or the project gives it are not stored as its own; unchecking
    one leaves it out of this conversation, checking it again brings it
    back (app/utils/context_scopes.py).
    """
    files = _strs(list(files))
    removed = _strs(list(removed))
    changed = _apply_removed(chat, removed)
    if scopes:
        from app.utils import context_scopes
        changed = context_scopes.note_selection(chat, scopes, files, removed) or changed
        given = set(context_scopes.scope_paths(scopes))
        files = [p for p in files if p not in given]
    new = _clean(chat, files)
    if new != get_selection(chat):
        chat[FIELD] = new
        changed = True
    return changed


def view(chat: Dict[str, Any], scopes: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    """``selection`` (None when never stored), ``record`` (the record's
    files with owners), ``scopes`` (what the folder and the project give
    it), ``excluded`` (those it leaves out) and ``shown``: what a file tree
    checks."""
    from app.utils import context_scopes
    scopes = scopes or {"project": [], "folder": [], "folderOwn": [],
                        "folderId": None, "folderName": None}
    selection = get_selection(chat)
    record = _record_owners(chat)
    shown = list(selection or [])
    shown += [r["path"] for r in record if r["path"] not in shown]
    shown += [p for p in context_scopes.effective(chat, scopes) if p not in shown]
    return {"selection": selection, "record": record, "shown": shown,
            "scopes": scopes, "excluded": context_scopes.excluded(chat)}


def _scopes(storage: Any, chat: Dict[str, Any]) -> Dict[str, Any]:
    from app.utils import context_scopes
    return context_scopes.scopes_for(storage, chat)


def _save(storage: Any, chat_file: Any, chat: Dict[str, Any],
          before: Dict[str, Any]) -> None:
    """Write what changed in ``chat`` since ``before`` (``record_fields`` of
    it as read), not the whole copy: this runs at the start of every turn
    a window sends, while other writers append to the same record."""
    now = int(time.time() * 1000)
    chat["lastActiveAt"] = now
    chat["_version"] = now
    save_changed_fields(storage, chat_file, chat, before)


def read_selection(conversation_id: Optional[str],
                   project_root: Optional[str]) -> Optional[Dict[str, Any]]:
    """``view`` of a conversation; None when it has no record."""
    try:
        from app.utils.chat_context_files import _open_record
        opened = _open_record(conversation_id, project_root)
        return None if opened is None else view(opened[2], _scopes(opened[0], opened[2]))
    except Exception as e:  # noqa: BLE001
        logger.debug(f"conversation_selection: read failed: {e}")
        return None


def write_selection(conversation_id: Optional[str], project_root: Optional[str],
                    files: Iterable[str], removed: Iterable[str] = ()) -> Optional[Dict[str, Any]]:
    """Store what a window's tree has checked.  None when there is no record."""
    try:
        from app.utils.chat_context_files import _open_record
        opened = _open_record(conversation_id, project_root)
        if opened is None:
            return None
        storage, chat_file, chat = opened
        before = record_fields(chat)
        scopes = _scopes(storage, chat)
        if store(chat, files, removed, scopes):
            _save(storage, chat_file, chat, before)
        return view(chat, scopes)
    except Exception as e:  # noqa: BLE001
        logger.warning(f"conversation_selection: write failed: {e}")
        return None


def write_scope_files(conversation_id: Optional[str], project_root: Optional[str],
                      scope: str, files: Iterable[str]) -> Optional[Dict[str, Any]]:
    """Replace the files of the conversation's folder (``scope="folder"``)
    or of the project.  Returns the conversation's view; None when it has
    no record.  Raises ValueError for a bad scope or an unfiled conversation."""
    from app.utils import context_scopes
    from app.utils.chat_context_files import _open_record
    opened = _open_record(conversation_id, project_root)
    if opened is None:
        return None
    storage, _chat_file, chat = opened
    context_scopes.set_files(storage, scope, files,
                             context_scopes.scopes_for(storage, chat)["folderId"])
    return view(chat, _scopes(storage, chat))


def turn_overlay_removed(conversation_id: Optional[str]) -> List[str]:
    return list(_turn_overlay_removed.get(conversation_id or "", []))


def resolve_turn_files(conversation_id: Optional[str], request_files: Any,
                       body: Any) -> List[str]:
    """The selection a turn is built from, given what the request carried.
    Stores the selection when a window is its author.  Never raises."""
    files = _strs(request_files)
    if not conversation_id:
        return files
    try:
        from app.utils import background_turn
        from app.utils.chat_context_files import _open_record
        cfg = body.get("config") if isinstance(body, dict) else None
        cfg = cfg if isinstance(cfg, dict) else {}
        background = background_turn.in_config(body)
        unattended = bool(cfg.get("server_started")) or background
        if not background:
            _turn_overlay_removed.pop(conversation_id, None)
        opened = _open_record(conversation_id,
                              cfg.get("project_root") or (body or {}).get("project_root"))
        if opened is None:
            return files
        storage, chat_file, chat = opened
        before = record_fields(chat)
        stored = get_selection(chat)
        # What the conversation's folder and the project give it, resolved
        # now (app/utils/context_scopes.py).  Added to whatever the turn is
        # built from; read again after a store, which may change what this
        # conversation leaves out.
        from app.utils import context_scopes
        scopes = context_scopes.scopes_for(storage, chat)

        def with_scopes(base: List[str]) -> List[str]:
            return base + [p for p in context_scopes.effective(chat, scopes) if p not in base]

        if unattended:
            if stored is not None:
                return with_scopes(stored)
            if files:
                return with_scopes(files)
            from app.utils.chat_spawn import turn_files
            return with_scopes(turn_files(conversation_id))   # what a window last sent

        sel = cfg.get("selection")
        if isinstance(sel, dict) and sel.get("conversation_id") == conversation_id:
            overlay = sel.get("overlay") if isinstance(sel.get("overlay"), dict) else None
            changed = store(chat, _strs(sel.get("files")),
                            [] if overlay else _strs(sel.get("removed")), scopes)
            if overlay and _strs(overlay.get("remove")):
                _turn_overlay_removed[conversation_id] = _strs(overlay.get("remove"))
            if changed:
                _save(storage, chat_file, chat, before)
            return with_scopes(files)                 # what that window shows

        if stored is not None:
            if files != stored:
                logger.info(f"📎 SELECTION: {conversation_id[:8]} built from its own "
                            f"{len(stored)} selected file(s), not the sending window's {len(files)}")
            return with_scopes(stored)
        if store(chat, files, (), scopes):            # first turn: adopt
            _save(storage, chat_file, chat, before)
            logger.info(f"📎 SELECTION: {conversation_id[:8]} adopted {len(files)} "
                        "file(s) from the sending window as its selection")
        return with_scopes(files)
    except Exception as e:  # noqa: BLE001 -- the turn goes ahead with what it carried
        logger.warning(f"conversation_selection: resolve failed (non-fatal): {e}")
        return files


def _reset_for_tests() -> None:
    _turn_overlay_removed.clear()
