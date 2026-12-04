"""
Conversation handoff endpoints (design/conversation-handoff.md).

A handoff is a CONSCIOUS move from one conversation segment to the next —
not compaction.  The source keeps its whole transcript and stays usable;
the continuation starts with an empty transcript and a handoff document
(``Chat.handoff``) injected as a per-turn prelude, plus the predecessor id
so it can retrieve any prior turn at full fidelity.

  GET   .../chats/{id}/handoff          state for the drawer / card
  PATCH .../chats/{id}/handoff/draft    user edits the living draft on a SOURCE
  PATCH .../chats/{id}/handoff          user edits the inherited doc on a CHILD
  POST  .../chats/{id}/handoff/commit   create the continuation

The model's side of the same record is the handoff_write tool
(app/mcp/tools/handoff_tools.py); both writers touch the same fields.

Every handler here awaits nothing and does blocking chat-file I/O, so each
is a plain ``def``: Starlette runs it on its worker threadpool instead of
parking the event loop.  Guarded by
tests/test_handoff_not_event_loop_blocking.py.
"""

import copy
import re
import time
import uuid
from typing import Any, Dict, List, Optional

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel

from app.utils.handoff_prelude import (
    DRAFT_FIELD, HANDOFF_FIELD, LINEAGE_KIND_HANDOFF, get_context_pressure,
    get_handoff_pressure, predecessor_chain,
)
from app.utils.logging_utils import logger
from app.utils.paths import get_project_dir

router = APIRouter(tags=["handoff"])


def _storage(project_id: str):
    from app.storage.chats import ChatStorage
    return ChatStorage(get_project_dir(project_id))


def _load(storage, chat_id: str) -> dict:
    raw = storage._read_json(storage._chat_file(chat_id))
    if not raw:
        raise HTTPException(status_code=404, detail="Conversation not found")
    return raw


def _resolve_source(project_id: str, chat_id: str):
    """Load a conversation from its real home: ``(storage, project_id, raw)``.

    A window sends the project it has open, not the conversation's own.  For
    a GLOBAL conversation the two differ, and the open project can hold a
    stale same-id copy with no messages (a shadow left by an earlier
    cross-project sync).  Committing against that shadow put the
    continuation in the wrong project, gave its document a 0-message
    source, and wrote the forward link onto the shadow.  See
    app/utils/chat_home.py for which copy is chosen; a continuation (empty
    by construction) is found even when the window's project lacks it.
    """
    from app.utils.chat_home import resolve_chat_home
    home = resolve_chat_home(project_id, get_project_dir(project_id), chat_id)
    if home is None:
        raise HTTPException(status_code=404, detail="Conversation not found")
    home_pid, storage, raw = home
    return storage, home_pid, raw


def _save(storage, project_id: str, raw: dict, fields: tuple) -> None:
    """Store ``fields`` of ``raw`` (set, or removed when absent) on the
    record as it is on disk now, under the record lock.

    ``raw`` was read when the request arrived.  Writing all of it back
    erased what a turn running in the conversation had stored since: a
    message, or the draft the model had just updated with handoff_write.
    """
    from app.utils.chat_message_ops import edit_record

    def edit(current: dict) -> bool:
        for name in fields:
            if name in raw:
                current[name] = raw[name]
            else:
                current.pop(name, None)
        return True

    if edit_record(storage, storage._chat_file(raw["id"]), edit) is None:
        raise HTTPException(status_code=404, detail="Conversation not found")
    try:
        from app.storage import chat_index
        chat_index.on_chat_written(raw["id"], project_id)
    except Exception as e:
        logger.debug(f"handoff: chat_index update skipped: {e}")


def _open_beads(storage, chat_id: str) -> List[Dict[str, Any]]:
    try:
        from app.storage.beads import load_bead_tree
        tree = load_bead_tree(chat_storage=storage, conversation_id=chat_id)
    except Exception:
        return []
    return [{"id": b.id, "content": b.content, "status": b.status}
            for b in tree.beads if b.status in ("active", "parked")]


_SEG_RE = re.compile(r"^(.*?)\s*\((\d+)\)\s*$")


def continuation_title(source_title: str) -> str:
    """'Foo' → 'Foo (2)'; 'Foo (2)' → 'Foo (3)'.  Pure; tested."""
    base = (source_title or "").strip() or "Conversation"
    m = _SEG_RE.match(base)
    if m:
        return f"{m.group(1)} ({int(m.group(2)) + 1})"
    return f"{base} (2)"


# ---------------------------------------------------------------------------

@router.get("/api/v1/projects/{project_id}/chats/{chat_id}/handoff")
def get_handoff_state(project_id: str, chat_id: str):
    storage, project_id, raw = _resolve_source(project_id, chat_id)
    messages = raw.get("messages") or []
    draft = raw.get(DRAFT_FIELD)
    handoff = raw.get(HANDOFF_FIELD)
    pressure = get_handoff_pressure(chat_id)
    # The prompt as sent, after the tributary fold.  Equal to ``pressure``
    # until folding starts; the token bar draws both when they differ.
    sent = get_context_pressure(chat_id)
    predecessors = [
        {"id": p.get("id"), "title": p.get("title"),
         "messageCount": len(p.get("messages") or []) if p.get("messages") is not None else None}
        for p in predecessor_chain(storage, raw)
    ]
    return {
        "conversationId": chat_id,
        "title": raw.get("title") or "",
        "messageCount": len(messages) if isinstance(messages, list) else 0,
        "draft": draft if isinstance(draft, dict) else None,
        "handoff": handoff if isinstance(handoff, dict) else None,
        "lineageKind": raw.get("lineageKind"),
        "branchedFrom": raw.get("branchedFrom"),
        "handedOffTo": raw.get("handedOffTo"),
        "predecessors": predecessors,
        "openBeads": _open_beads(storage, chat_id),
        "additionalFiles": raw.get("additionalFiles") or [],
        "contextPressure": round(pressure, 3) if pressure is not None else None,
        "sentPressure": round(sent, 3) if sent is not None else None,
    }


class DocumentBody(BaseModel):
    document: str


@router.patch("/api/v1/projects/{project_id}/chats/{chat_id}/handoff/draft")
def edit_draft(project_id: str, chat_id: str, body: DocumentBody):
    """User edit of the living draft.  An empty document CLEARS the draft
    (the one way to stop the per-turn "update the draft" instruction short
    of committing)."""
    storage, project_id, raw = _resolve_source(project_id, chat_id)
    now = int(time.time() * 1000)
    text = (body.document or "").strip()
    if not text:
        raw.pop(DRAFT_FIELD, None)
        _save(storage, project_id, raw, (DRAFT_FIELD,))
        return {"ok": True, "draft": None, "cleared": True}
    existing = raw.get(DRAFT_FIELD) if isinstance(raw.get(DRAFT_FIELD), dict) else {}
    messages = raw.get("messages") or []
    raw[DRAFT_FIELD] = {
        **existing,
        "document": text,
        "generatedAt": existing.get("generatedAt") or now,
        "updatedAt": now,
        "editedAt": now,
        "sourceMessageCount": len(messages) if isinstance(messages, list) else 0,
    }
    _save(storage, project_id, raw, (DRAFT_FIELD,))
    return {"ok": True, "draft": raw[DRAFT_FIELD]}


@router.patch("/api/v1/projects/{project_id}/chats/{chat_id}/handoff")
def edit_inherited(project_id: str, chat_id: str, body: DocumentBody):
    """User edit of a CONTINUATION's inherited document.  Takes effect on
    the child's next turn (the prelude re-reads the record); no message is
    created."""
    storage, project_id, raw = _resolve_source(project_id, chat_id)
    existing = raw.get(HANDOFF_FIELD)
    if not isinstance(existing, dict):
        raise HTTPException(status_code=400,
                            detail="This conversation is not a handoff continuation")
    text = (body.document or "").strip()
    if not text:
        raise HTTPException(status_code=400,
                            detail="A continuation's handoff document cannot be empty")
    now = int(time.time() * 1000)
    raw[HANDOFF_FIELD] = {**existing, "document": text, "editedAt": now}
    _save(storage, project_id, raw, (HANDOFF_FIELD,))
    return {"ok": True, "handoff": raw[HANDOFF_FIELD]}


class CommitBody(BaseModel):
    # Final document text (the drawer's edited copy).  Falls back to the
    # stored draft when omitted.
    document: Optional[str] = None
    # Files the continuation opens with.  Defaults to the source's
    # additionalFiles.
    workingSet: Optional[List[str]] = None
    title: Optional[str] = None


@router.post("/api/v1/projects/{project_id}/chats/{chat_id}/handoff/commit")
def commit_handoff(project_id: str, chat_id: str, body: CommitBody):
    storage, project_id, src = _resolve_source(project_id, chat_id)
    now = int(time.time() * 1000)

    draft = src.get(DRAFT_FIELD) if isinstance(src.get(DRAFT_FIELD), dict) else {}
    document = (body.document if body.document is not None else draft.get("document") or "").strip()
    if not document:
        raise HTTPException(status_code=400,
                            detail="No handoff document: write a draft first")

    src_messages = src.get("messages") or []
    src_count = len(src_messages) if isinstance(src_messages, list) else 0
    user_edited = body.document is not None and body.document.strip() != (draft.get("document") or "").strip()

    child_id = str(uuid.uuid4())
    child: Dict[str, Any] = {
        "id": child_id,
        "title": (body.title or "").strip() or continuation_title(src.get("title") or ""),
        "messages": [],
        "createdAt": now,
        "lastActiveAt": now,
        "lastAccessedAt": now,
        "_version": now,
        "projectId": project_id,
        "folderId": src.get("folderId"),
        "groupId": src.get("groupId"),
        "isActive": True,
        # Visible wherever the source is: a continuation of a global
        # conversation that is not itself global disappears from the
        # window the user was working in.
        "isGlobal": bool(src.get("isGlobal")),
        "contextIds": src.get("contextIds") or [],
        "skillIds": src.get("skillIds") or [],
        "additionalFiles": (body.workingSet if body.workingSet is not None
                            else (src.get("additionalFiles") or [])),
        "additionalPrompt": src.get("additionalPrompt"),
        "branchedFrom": chat_id,
        "lineageKind": LINEAGE_KIND_HANDOFF,
        # Shared bead tree (b2): the continuation tracks the SAME open
        # threads as the source, not copies of them.
        "lineageRootId": src.get("lineageRootId") or chat_id,
        HANDOFF_FIELD: {
            "document": document,
            "generatedAt": draft.get("generatedAt") or now,
            "editedAt": now if user_edited else draft.get("editedAt"),
            "sourceMessageCount": src_count,
            "tokenEstimate": max(1, len(document) // 4),
        },
    }
    # As chat_spawn.build_handoff_child carries them.  Without placements a
    # continuation got back every tool its source had moved within reach
    # (2026-12-04: Slack's 74 tools in a continuation that then started at
    # 99.6% of the window).
    from app.utils.chat_spawn import INHERITED_PREFERENCES
    for pref in INHERITED_PREFERENCES:
        if src.get(pref):
            child[pref] = copy.deepcopy(src[pref])
    from app.utils.tool_result_store import inherit
    child["_retainedResultsInheritance"] = inherit(chat_id, child_id, None, handoff=True, seal=True)
    storage._write_json(storage._chat_file(child_id), child)
    try:
        from app.storage import chat_index
        chat_index.on_chat_written(child_id, project_id)
    except Exception as e:
        logger.debug(f"handoff: chat_index update skipped: {e}")

    # The tree's peer-file index exists from the handoff on, as it does
    # after a spawn, so a file the source writes afterwards (a diff applied
    # there) is listed for the continuation (app/utils/peer_files.py).
    from app.utils import peer_files
    peer_files.ensure_index(storage, child["lineageRootId"])

    # Source: link forward; keep the draft (it keeps living if the user
    # continues here), reflecting a pre-commit edit into it.  Never locked.
    src["handedOffTo"] = child_id
    if user_edited:
        src[DRAFT_FIELD] = {**draft, "document": document, "editedAt": now,
                            "updatedAt": now, "generatedAt": draft.get("generatedAt") or now,
                            "sourceMessageCount": src_count}
    _save(storage, project_id, src, ("handedOffTo", DRAFT_FIELD))
    # A source that holds a place in a supervised spawn tree (a parent
    # waiting on reporting children, or such a child): the continuation
    # takes that place on the next supervisor pass; ask for one now rather
    # than at the next sweep (design/spawn-supervisor.md, "Replace").
    from app.utils import spawn_supervisor
    spawn_supervisor.on_handoff_committed(chat_id)
    # Applies of this conversation's diffs are reported to the continuation
    # from here on, and a turn held here for them stops waiting
    # (design/await-diff-apply.md, "After a handoff").
    from app.utils import apply_ledger
    apply_ledger.hand_off(chat_id, child_id)

    logger.info(f"⇢ handoff: {chat_id[:8]} ({src_count} msgs) → {child_id[:8]} "
                f"'{child['title']}' ({len(document)} chars)")
    return {
        "ok": True,
        "child": {k: v for k, v in child.items() if k != "messages"},
        "sourceId": chat_id,
        "handedOffTo": child_id,
    }


@router.post("/api/v1/projects/{project_id}/chats/{chat_id}/handoff/drafter")
def create_drafter(project_id: str, chat_id: str):
    """Create an empty conversation that drafts THIS one's handoff by reading
    it in windows (app/utils/handoff_drafter.py).  For a source too large to
    run the drafting turn itself.  Returns the record and its first prompt;
    the client sends the prompt.  The source is not modified."""
    from app.utils.handoff_drafter import drafter_prompt, new_drafter_record
    storage, project_id, src = _resolve_source(project_id, chat_id)
    now = int(time.time() * 1000)
    rec = new_drafter_record(src, chat_id, project_id, now)
    storage._write_json(storage._chat_file(rec["id"]), rec)
    try:
        from app.storage import chat_index
        chat_index.on_chat_written(rec["id"], project_id)
    except Exception as e:
        logger.debug(f"handoff: chat_index update skipped: {e}")
    msgs = src.get("messages") or []
    count = len(msgs) if isinstance(msgs, list) else 0
    logger.info(f"✎ handoff drafter {rec['id'][:8]} for {chat_id[:8]} ({count} msgs)")
    return {
        "ok": True,
        "drafter": {k: v for k, v in rec.items() if k != "messages"},
        "prompt": drafter_prompt(chat_id, src.get("title") or "", count),
    }
