"""Peer files: what the other conversations in a tree have written
(design/context-scopes.md, step 3).

One index per lineage root, ``<project>/lineage/<rootId>.json``, of every
project file a conversation in that tree wrote: path, size, hash, writer,
time.  Each conversation in the tree is shown the entries it did not write
itself and does not already hold, as one handle line each in the per-turn
part of its prompt.  No content is sent; ``file_read`` reads a peer file
and ``context_add_file`` keeps it.

This replaces a side effect.  A browser tab's file selection is one list
for every conversation it submits, and a write by the conversation on
screen was mirrored into it, so a sibling typed into from the same tab got
that file's content.  Spawn inheritance no longer copies working files as
content (app/utils/context_budget.py); this is how a child still learns
what its peers produced.

The index is kept beside the chat records, written through the chat
storage so it is encrypted at rest when they are.  It exists only for
trees: it is created when a conversation spawns children, or on the first
write by a conversation that has a lineage root.  A conversation with
neither writes nothing here.

Every entry point swallows its own errors: recording a peer file is a side
effect of a write and listing them is a side effect of building a prompt.
"""
from __future__ import annotations

import hashlib
import os
import threading
import time
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional

from app.utils.logging_utils import logger

MAX_LINES = 50          # peer lines shown to the model per turn
MAX_ENTRIES = 2000      # entries kept per tree; the oldest are dropped
_lock = threading.Lock()


def root_of(chat: Dict[str, Any]) -> Optional[str]:
    return chat.get("lineageRootId") or chat.get("id")


def _parent_of(chat: Dict[str, Any]) -> Optional[str]:
    return chat.get("spawnedBy") or chat.get("branchedFrom")


def index_path(storage: Any, root_id: str) -> Path:
    from app.storage.base import contained_path
    return contained_path(Path(storage.chats_dir).parent / "lineage", f"{root_id}.json")


def _read(storage: Any, root_id: str) -> Dict[str, Any]:
    path = index_path(storage, root_id)
    if not path.exists():
        return {}
    data = storage._read_json(path)
    files = (data or {}).get("files")
    return files if isinstance(files, dict) else {}


def ensure_index(storage: Any, root_id: Optional[str]) -> bool:
    """Create the tree's index if it has none.  Called when a conversation
    spawns children, so the root's later writes are recorded too."""
    if not root_id:
        return False
    try:
        with _lock:
            path = index_path(storage, root_id)
            if path.exists():
                return False
            storage._write_json(path, {"root": root_id, "files": {}})
            return True
    except Exception as e:  # noqa: BLE001
        logger.debug(f"peer_files: ensure_index({root_id}) failed: {e}")
        return False


def _sha256(abs_path: str) -> Optional[str]:
    try:
        with open(abs_path, "rb") as f:
            return hashlib.sha256(f.read()).hexdigest()
    except OSError:
        return None


def record_write(storage: Any, chat: Dict[str, Any], rel: str, tokens: int,
                 abs_path: str, now: Optional[int] = None) -> bool:
    """Record that ``chat`` wrote project file ``rel``.  True when recorded."""
    try:
        cid, root = chat.get("id"), root_of(chat)
        if not cid or not root or not rel:
            return False
        with _lock:
            path = index_path(storage, root)
            # Not part of a tree: no lineage root, and nothing spawned from it.
            if not chat.get("lineageRootId") and not path.exists():
                return False
            files = _read(storage, root)
            prev = files.get(rel) if isinstance(files.get(rel), dict) else {}
            files[rel] = {
                "path": rel, "tokens": int(tokens or 0), "hash": _sha256(abs_path),
                "writer": cid, "title": chat.get("title") or "",
                "parent": _parent_of(chat),
                "at": int(now or time.time() * 1000),
                "writes": int(prev.get("writes") or 0) + 1,
            }
            if len(files) > MAX_ENTRIES:
                keep = sorted(files.values(), key=lambda e: -int(e.get("at") or 0))[:MAX_ENTRIES]
                files = {e["path"]: e for e in keep}
            storage._write_json(path, {"root": root, "files": files})
        return True
    except Exception as e:  # noqa: BLE001
        logger.debug(f"peer_files: record_write({rel}) failed: {e}")
        return False


def _is_near(entry: Dict[str, Any], cid: str, parent: Optional[str]) -> bool:
    """Written by this conversation's parent, a child of it, or a sibling."""
    return (entry.get("writer") == parent and parent is not None) \
        or entry.get("parent") == cid \
        or (parent is not None and entry.get("parent") == parent)


def peers_for(storage: Any, chat: Dict[str, Any], project_root: Optional[str],
              exclude: Iterable[str] = ()) -> List[Dict[str, Any]]:
    """The tree's files this conversation did not write and does not hold:
    parent, children and siblings first, newest first within each group.
    Files that no longer exist are left out.  Never raises."""
    try:
        cid, root = chat.get("id"), root_of(chat)
        if not cid or not root:
            return []
        skip = set(exclude)
        parent = _parent_of(chat)
        out = []
        for rel, entry in _read(storage, root).items():
            if not isinstance(entry, dict) or entry.get("writer") == cid or rel in skip:
                continue
            if project_root and not os.path.isfile(os.path.join(project_root, rel)):
                continue
            out.append({**entry, "near": _is_near(entry, cid, parent)})
        out.sort(key=lambda e: (0 if e["near"] else 1, -int(e.get("at") or 0)))
        return out
    except Exception as e:  # noqa: BLE001
        logger.debug(f"peer_files: peers_for failed: {e}")
        return []


def peers_for_conversation(chat: Dict[str, Any], project_root: Optional[str],
                           exclude: Iterable[str] = ()) -> List[Dict[str, Any]]:
    """``peers_for`` for a caller that holds only the record."""
    try:
        from app.utils.conversation_references import _open_chat
        opened = _open_chat(chat.get("id") or "", project_root)
        if opened is None:
            return []
        return peers_for(opened[0], chat, project_root, exclude)
    except Exception as e:  # noqa: BLE001
        logger.debug(f"peer_files: peers_for_conversation failed: {e}")
        return []


def _age(at: Any, now: Optional[int] = None) -> str:
    try:
        secs = max(0, int(((now or time.time() * 1000) - int(at)) / 1000))
    except (TypeError, ValueError):
        return "at an unknown time"
    if secs < 90:
        return "just now"
    if secs < 5400:
        return f"{secs // 60} min ago"
    if secs < 172800:
        return f"{secs // 3600} h ago"
    return f"{secs // 86400} days ago"


def format_notice(entries: List[Dict[str, Any]], now: Optional[int] = None) -> str:
    """The per-turn text for the model.  "" when there are no peer files."""
    if not entries:
        return ""
    lines = []
    for e in entries[:MAX_LINES]:
        size = f"~{int(e['tokens']):,} tokens" if e.get("tokens") else "size unknown"
        who = f'"{e["title"]}"' if e.get("title") else "another conversation"
        lines.append(f"- {e['path']} ({size}; written by {who} {_age(e.get('at'), now)})")
    if len(entries) > MAX_LINES:
        lines.append(f"... and {len(entries) - MAX_LINES} more (context_list_files lists all)")
    return ("Peer files: written by other conversations working under the same starting "
            "conversation as this one. They are NOT in context (their content is not "
            "shown). Read one with file_read when it bears on your task; context_add_file "
            "keeps it in context.\n" + "\n".join(lines))
