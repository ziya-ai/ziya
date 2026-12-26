"""Files a chat folder or the project gives every conversation under it
(design/context-scopes.md, step 5).

The file tree's scope menu has four scopes.  Two are per conversation
(app/utils/conversation_selection.py): *Conversation*, its stored
selection, and *Tab*, one browser tab's changes to it.  The other two are
kept here:

  Folder   files for every conversation in a chat folder, and in the
           folders nested under it;
  Project  files for every conversation in the project.

They are resolved when a turn is assembled, never copied onto the
conversations, so a change reaches every conversation at its next turn.
A conversation can leave one out for itself: unchecking a folder or
project file while the scope is Conversation records it in
``_scopeExcludedFiles`` on that conversation; checking it again clears it.

The lists live in ``<project>/context_scopes.json``, written through the
chat storage (encrypted at rest when the records are).  Not on the folder
records: the browser pushes those whole.

Read paths never raise; they return no files.
"""
from __future__ import annotations

import threading
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Tuple

from app.utils.logging_utils import logger

EXCLUDED_FIELD = "_scopeExcludedFiles"
SCOPES = ("folder", "project")
MAX_FILES = 2000
_lock = threading.Lock()


def _strs(value: Any) -> List[str]:
    out: List[str] = []
    for p in value if isinstance(value, (list, tuple)) else []:
        if isinstance(p, str) and p and p not in out:
            out.append(p)
    return out


def _path(storage: Any) -> Path:
    return Path(storage.chats_dir).parent / "context_scopes.json"


def _read(storage: Any) -> Dict[str, Any]:
    path = _path(storage)
    data = storage._read_json(path) if path.exists() else None
    data = data if isinstance(data, dict) else {}
    folders = data.get("folders")
    return {"project": _strs(data.get("project")),
            "folders": {k: _strs(v) for k, v in folders.items()} if isinstance(folders, dict) else {}}


def folder_chain(storage: Any, chat: Dict[str, Any]) -> List[Tuple[str, str]]:
    """``(id, name)`` of the conversation's folder and its ancestors,
    nearest first.  Empty for an unfiled conversation."""
    gid = chat.get("groupId") or chat.get("folderId")
    if not gid:
        return []
    try:
        from app.storage.groups import ChatGroupStorage
        groups = {g.id: g for g in ChatGroupStorage(Path(storage.chats_dir).parent).list()}
    except Exception as e:  # noqa: BLE001
        logger.debug(f"context_scopes: folder lookup failed: {e}")
        return []
    chain: List[Tuple[str, str]] = []
    seen = set()
    while gid and gid in groups and gid not in seen:
        seen.add(gid)
        chain.append((gid, groups[gid].name))
        gid = getattr(groups[gid], "parentId", None)
    return chain


def scopes_for(storage: Any, chat: Dict[str, Any]) -> Dict[str, Any]:
    """``project``: the project's files.  ``folder``: those of the
    conversation's folder and its ancestors.  ``folderOwn``: the nearest
    folder's alone, which is the list the Folder scope edits."""
    empty = {"project": [], "folder": [], "folderOwn": [], "folderId": None, "folderName": None}
    try:
        data = _read(storage)
        chain = folder_chain(storage, chat)
        folder: List[str] = []
        for gid, _name in chain:
            folder += [p for p in data["folders"].get(gid, []) if p not in folder]
        return {"project": data["project"], "folder": folder,
                "folderOwn": data["folders"].get(chain[0][0], []) if chain else [],
                "folderId": chain[0][0] if chain else None,
                "folderName": chain[0][1] if chain else None}
    except Exception as e:  # noqa: BLE001
        logger.debug(f"context_scopes: scopes_for failed: {e}")
        return empty


def scope_paths(scopes: Dict[str, Any]) -> List[str]:
    """Every path a folder or the project contributes, project first."""
    out = list(scopes.get("project") or [])
    return out + [p for p in (scopes.get("folder") or []) if p not in out]


def excluded(chat: Dict[str, Any]) -> List[str]:
    return _strs(chat.get(EXCLUDED_FIELD))


def effective(chat: Dict[str, Any], scopes: Dict[str, Any]) -> List[str]:
    """The folder and project files this conversation gets."""
    out = set(excluded(chat))
    return [p for p in scope_paths(scopes) if p not in out]


def note_selection(chat: Dict[str, Any], scopes: Dict[str, Any],
                   files: Iterable[str], removed: Iterable[str]) -> bool:
    """A window showing the conversation has ``files`` checked and the user
    unchecked ``removed``.  A folder or project file among ``removed`` is
    left out of this conversation; one among ``files`` is no longer."""
    paths = set(scope_paths(scopes))
    before = excluded(chat)
    checked = set(_strs(list(files)))
    after = [p for p in before if p in paths and p not in checked]
    after += [p for p in _strs(list(removed)) if p in paths and p not in checked and p not in after]
    if after == before:
        return False
    chat[EXCLUDED_FIELD] = after
    return True


def set_files(storage: Any, scope: str, files: Iterable[str],
              folder_id: Optional[str] = None) -> List[str]:
    """Replace a scope's list.  Raises ValueError for a bad scope."""
    if scope not in SCOPES:
        raise ValueError(f"scope must be one of {SCOPES}.")
    if scope == "folder" and not folder_id:
        raise ValueError("This conversation is not in a folder.")
    clean = _strs(list(files))
    if len(clean) > MAX_FILES:
        raise ValueError(f"{len(clean)} files; the limit is {MAX_FILES}.")
    with _lock:
        data = _read(storage)
        if scope == "project":
            data["project"] = clean
        elif clean:
            data["folders"][folder_id] = clean
        else:
            data["folders"].pop(folder_id, None)
        storage._write_json(_path(storage), data)
    return clean
