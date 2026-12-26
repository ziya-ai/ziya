"""
Chat and chat group API endpoints.

Handlers in this module are deliberately plain ``def``, NOT ``async def``.

Every one of them does synchronous file I/O against the on-disk chat records
(read, JSON-parse, decrypt, write-and-rename) and none of them awaits
anything.  Declared ``async def``, that work executes directly on the asyncio
event loop with nothing to yield at, so for its whole duration no other
request in the process is serviced — including the folder scan progress poll,
conversation sync, and chat lazy-loads.

That is not a latent concern: on a project with ~1500 chat files,
``list_chats`` measured 225 ms on a quiet loop but 20.6 s while a background
folder scan was running, because the scan is CPU-bound Python that holds the
GIL in bursts and an un-yielding coroutine cannot get out of its way.  The
user-visible result was an empty conversation list for minutes on a cold
start into a large project.

As plain ``def``, Starlette dispatches each handler to its AnyIO worker
threadpool, which is exactly the offload ``asyncio.to_thread`` would give —
without needing to restructure the bodies.  ``HTTPException`` raised from a
worker thread propagates identically.

If you add a handler here, keep it ``def`` unless it genuinely needs to
await something; if it does, wrap the blocking work in
``await asyncio.to_thread(...)`` rather than calling it inline.
``tests/test_chat_api_not_event_loop_blocking.py`` enforces this.
"""
from fastapi import APIRouter, Body, HTTPException, Query
from fastapi.responses import Response
from pydantic import BaseModel, TypeAdapter
from typing import Any, List, Optional
from contextlib import ExitStack
from datetime import timedelta
import itertools
import json
import time
import uuid

from ..utils.logging_utils import get_mode_aware_logger
from ..models.chat import Chat, ChatCreate, ChatUpdate, ChatSummary, Message, ChatBulkSync, ChatGroupBulkSync
from ..models.group import ChatGroup, ChatGroupCreate, ChatGroupUpdate
from ..storage.projects import ProjectStorage
from ..storage.chats import ChatStorage
from ..storage.global_items import collect_global_chats, collect_global_chat_summaries, collect_global_groups
from ..storage.groups import ChatGroupStorage
from ..utils.paths import get_ziya_home, get_project_dir
from ..utils.chat_message_ops import (
    MessageOpError, TOMBSTONE_FIELD, chat_record_lock, edit_record, merge_messages,
    rewind as _op_rewind, delete_message as _op_delete, patch_message as _op_patch,
)
from ..utils.chat_title import merge_title

logger = get_mode_aware_logger(__name__)
router = APIRouter(tags=["chats"])

# A handler's return value that is not a Response is encoded by FastAPI
# (jsonable_encoder) on the event loop, after the handler's worker thread
# has returned.  For the chat listing that is a pure-Python walk of every
# field of ~2,000 records: 349 ms on an idle interpreter, and several
# seconds while a folder scan or a chat search holds the GIL (stall report
# of 2026-12-06).  These adapters serialize in the handler, on its worker
# thread, in pydantic-core (9 ms for the same listing).
_SUMMARY_LIST = TypeAdapter(List[ChatSummary])
_CHAT_LIST = TypeAdapter(List[Chat])


def _json_response(adapter: TypeAdapter, value: Any) -> Response:
    return Response(content=adapter.dump_json(value), media_type="application/json")


def _plain_json_response(value: Any) -> Response:
    """As _json_response, for a value already made of dicts, lists, strings
    and numbers."""
    return Response(
        content=json.dumps(value, ensure_ascii=False, allow_nan=False,
                           separators=(",", ":")).encode("utf-8"),
        media_type="application/json")


def get_chat_storage(project_id: str) -> ChatStorage:
    ziya_home = get_ziya_home()
    project_storage = ProjectStorage(ziya_home)
    project = project_storage.get(project_id)
    
    if not project:
        raise HTTPException(status_code=404, detail="Project not found")
    
    return ChatStorage(get_project_dir(project_id))

def get_group_storage(project_id: str) -> ChatGroupStorage:
    ziya_home = get_ziya_home()
    project_storage = ProjectStorage(ziya_home)
    project = project_storage.get(project_id)
    
    if not project:
        raise HTTPException(status_code=404, detail="Project not found")
    
    return ChatGroupStorage(get_project_dir(project_id))

# Chat Groups

def _chat_to_summary(chat: Chat) -> ChatSummary:
    """Convert a full Chat to a ChatSummary for list endpoints."""
    chat_extra = chat.model_dump()
    version = chat_extra.get('_version') or chat.lastActiveAt
    return ChatSummary(
        id=chat.id,
        title=chat.title,
        groupId=chat.groupId,
        contextIds=chat.contextIds,
        skillIds=chat.skillIds,
        additionalFiles=chat.additionalFiles,
        messageCount=len(chat.messages),
        createdAt=chat.createdAt,
        lastActiveAt=chat.lastActiveAt,
        delegateMeta=chat.delegateMeta,
        branchedFrom=chat.branchedFrom,
        branchedAtMessageIndex=chat.branchedAtMessageIndex,
        branchedFromLabel=chat.branchedFromLabel,
        lineageKind=chat.lineageKind,
        handedOffTo=chat.handedOffTo,
        hasHandoff=chat.handoff is not None,
        spawnedBy=chat_extra.get('spawnedBy')
        if isinstance(chat_extra.get('spawnedBy'), str) else None,
        # Via the dump, not attribute access: Chat carries these as extras
        # (extra="allow"), so \`chat.flags\` raises AttributeError on any
        # record that has never been flagged.
        flags=chat_extra.get('flags') if isinstance(chat_extra.get('flags'), list) else [],
        flagColor=chat_extra.get('flagColor'),
        pinned=chat_extra.get('pinned') is True,
        **({'_version': version} if version else {}),
        **({'isGlobal': True}),
    )


# TaskPlan fields that are large and only needed while a plan is active.
# Once a plan reaches a terminal status, the frontend's polling/launch
# code paths short-circuit on `status` before reading these.  Stripping
# them on terminal plans keeps the chat-groups list response small
# (this user's project: ~587 KB → ~7 KB of taskPlan data).
_TERMINAL_PLAN_STATUSES = {"completed", "completed_partial", "cancelled"}
_TASKPLAN_HEAVY_FIELDS = ("task_list", "delegate_specs", "crystals", "task_graph")


def _strip_terminal_taskplans(groups):
    """Return a copy of `groups` with heavy taskPlan fields removed on terminal plans.

    Active (non-terminal) plans pass through untouched because the frontend
    polling loop reads delegate_specs/crystals on them.
    """
    out = []
    for g in groups:
        tp = getattr(g, "taskPlan", None)
        if tp and tp.get("status") in _TERMINAL_PLAN_STATUSES:
            slim = {k: v for k, v in tp.items() if k not in _TASKPLAN_HEAVY_FIELDS}
            # Pydantic BaseModel.copy(update=...) returns a shallow-modified copy.
            out.append(g.copy(update={"taskPlan": slim}))
        else:
            out.append(g)
    return out


@router.get("/api/v1/projects/{project_id}/chat-groups", response_model=List[ChatGroup])
def list_chat_groups(project_id: str):
    """List all chat groups, including global groups from other projects.

    Heavy taskPlan fields (task_list, delegate_specs, crystals, task_graph)
    are stripped from groups whose plan has reached a terminal status —
    the frontend never reads them after that point.
    """
    storage = get_group_storage(project_id)
    groups = storage.list()

    # Include global groups from other projects
    existing_ids = {g.id for g in groups}
    ziya_home = get_ziya_home()
    for global_group in collect_global_groups(ziya_home, exclude_project_id=project_id):
        if global_group.id not in existing_ids:
            groups.append(global_group)
            existing_ids.add(global_group.id)

    return _strip_terminal_taskplans(sorted(groups, key=lambda g: g.order))

@router.post("/api/v1/projects/{project_id}/chat-groups", response_model=ChatGroup)
def create_chat_group(project_id: str, data: ChatGroupCreate):
    """Create a chat group."""
    storage = get_group_storage(project_id)
    return storage.create(data)

@router.put("/api/v1/projects/{project_id}/chat-groups/{group_id}", response_model=ChatGroup)
def update_chat_group(project_id: str, group_id: str, data: ChatGroupUpdate):
    """Update a chat group."""
    storage = get_group_storage(project_id)
    group = storage.update(group_id, data)
    
    if not group:
        raise HTTPException(status_code=404, detail="Group not found")
    
    return group

@router.post("/api/v1/projects/{project_id}/chat-groups/{group_id}/global")
def set_chat_group_global(project_id: str, group_id: str, body: dict):
    """Atomically set a folder's isGlobal flag.

    Single source of truth for the global flag.  Frontend calls this
    instead of toggling locally and relying on the bulk-sync debounced
    round-trip; this gives the toggle immediate, durable, race-free
    semantics (next sync cycle mirrors the on-disk state into IDB).
    """
    is_global = bool(body.get("isGlobal", False))
    storage = get_group_storage(project_id)
    # PenPal #129 [CWE-667]: single lock scope over the whole read-modify-write
    # (uses the private _read/_write helpers, which do NOT lock, so no nesting).
    with storage._exclusive_lock():
        groups_file = storage._read_groups_file()
        target = None
        for g in groups_file.groups:
            if g.id == group_id:
                target = g
                break
        if not target:
            raise HTTPException(status_code=404, detail="Group not found")
        # ChatGroup uses model_config = {"extra": "allow"}, so we can stamp
        # arbitrary fields including isGlobal directly on the model.
        extra = target.model_dump()
        extra["isGlobal"] = is_global
        extra["updatedAt"] = int(time.time() * 1000)
        # Re-validate as ChatGroup to catch corruption, then persist via the
        # storage layer's atomic file-rename pattern.
        updated = ChatGroup(**extra)
        for i, g in enumerate(groups_file.groups):
            if g.id == group_id:
                groups_file.groups[i] = updated
                break
        storage._write_groups_file(groups_file)
    logger.info(f"set_chat_group_global[{project_id[:8]}] {group_id[:8]} -> {is_global}")
    return updated


@router.delete("/api/v1/projects/{project_id}/chat-groups/{group_id}")
def delete_chat_group(project_id: str, group_id: str):
    """Delete a chat group (chats become ungrouped)."""
    storage = get_group_storage(project_id)
    chat_storage = get_chat_storage(project_id)
    
    # Ungroup all chats in this group
    for chat in chat_storage.list(group_id=group_id):
        chat_storage.update(chat.id, ChatUpdate(groupId=None))
    
    if not storage.delete(group_id):
        raise HTTPException(status_code=404, detail="Group not found")
    
    return {"deleted": True}

@router.put("/api/v1/projects/{project_id}/chat-groups/reorder")
def reorder_chat_groups(project_id: str, ordered_ids: List[str]):
    """Reorder chat groups."""
    storage = get_group_storage(project_id)
    return storage.reorder(ordered_ids)

@router.post("/api/v1/projects/{project_id}/chat-groups/bulk-sync")
def bulk_sync_groups(project_id: str, data: ChatGroupBulkSync):
    """
    Bulk upsert chat groups/folders from frontend (cross-port sync).
    For each group: if server version is newer, skip. Otherwise upsert.
    """
    storage = get_group_storage(project_id)
    
    results = {"created": 0, "updated": 0, "skipped": 0, "errors": []}
    
    # PenPal #129 [CWE-667]: one lock scope for the ENTIRE bulk operation, not
    # one per loop iteration — otherwise each iteration's read-modify-write can
    # interleave with a concurrent writer and the final file reflects only one
    # of the operations. get()/_read/_write inside are unlocked, so nesting
    # them under this single lock does not self-deadlock.
    with storage._exclusive_lock():
        for group_data in data.groups:
            try:
                existing = storage.get(group_data.id)

                if existing:
                    incoming_dump = group_data.model_dump()
                    existing_dump = existing.model_dump()
                    incoming_ver = incoming_dump.get('updatedAt') or existing_dump.get('createdAt') or 0
                    existing_ver = existing_dump.get('updatedAt') or existing.createdAt or 0

                    if incoming_ver >= existing_ver:
                        groups_file = storage._read_groups_file()
                        groups_file.groups = [
                            ChatGroup(**incoming_dump) if g.id == group_data.id else g
                            for g in groups_file.groups
                        ]
                        storage._write_groups_file(groups_file)
                        results["updated"] += 1
                    else:
                        results["skipped"] += 1
                else:
                    groups_file = storage._read_groups_file()
                    groups_file.groups.append(ChatGroup(**group_data.model_dump()))
                    storage._write_groups_file(groups_file)
                    results["created"] += 1
            except Exception as e:
                results["errors"].append({"id": group_data.id, "error": str(e)})
    
    return results

# Chats

@router.get("/api/v1/projects/{project_id}/chats")
def list_chats(
    project_id: str,
    group_id: Optional[str] = Query(None),
    limit: Optional[int] = Query(None),
    offset: Optional[int] = Query(0),
    include_messages: bool = Query(False)
):
    """List all chats for a project. Use include_messages=true for full chat data."""
    t_start = time.perf_counter()
    t_phase = time.perf_counter()
    storage = get_chat_storage(project_id)
    t_storage_setup = time.perf_counter() - t_phase
    
    if include_messages:
        chats = storage.list(group_id=group_id)
        # Include global chats from other projects
        existing_ids = {c.id for c in chats}
        ziya_home = get_ziya_home()
        for global_chat in collect_global_chats(ziya_home, exclude_project_id=project_id):
            if global_chat.id not in existing_ids:
                chats.append(global_chat)
                existing_ids.add(global_chat.id)
        if limit:
            chats = chats[offset:offset + limit]
        return _json_response(_CHAT_LIST, chats)
    
    t_phase = time.perf_counter()
    summaries = storage.list_summaries(group_id=group_id)
    t_list_summaries = time.perf_counter() - t_phase

    t_phase = time.perf_counter()
    # Include global chat summaries from other projects (fast path: skips Chat validation)
    existing_ids = {s.id for s in summaries}
    ziya_home = get_ziya_home()
    n_global = 0
    for global_summary in collect_global_chat_summaries(ziya_home, exclude_project_id=project_id):
        if global_summary.id not in existing_ids:
            summaries.append(global_summary)
            existing_ids.add(global_summary.id)
            n_global += 1
    t_globals = time.perf_counter() - t_phase
    
    t_phase = time.perf_counter()
    # Apply pagination
    if limit:
        summaries = summaries[offset:offset + limit]
    t_paginate = time.perf_counter() - t_phase

    elapsed_ms = (time.perf_counter() - t_start) * 1000
    logger.debug(
        f"list_chats[{project_id[:8]}] {len(summaries)} summaries in {elapsed_ms:.0f}ms "
        f"(setup={t_storage_setup*1000:.0f}ms list_summaries={t_list_summaries*1000:.0f}ms "
        f"globals={t_globals*1000:.0f}ms[+{n_global}] paginate={t_paginate*1000:.0f}ms)"
    )
    
    return _json_response(_SUMMARY_LIST, summaries)

# Newest search number per browser page (the ``client`` query parameter).
_search_seq = itertools.count(1)
_latest_search: dict = {}


@router.get("/api/v1/projects/{project_id}/chats/search")
def search_chats_endpoint(
    project_id: str,
    q: str = Query(..., min_length=1),
    all_projects: bool = Query(False),
    case_sensitive: bool = Query(False),
    max_snippet_length: int = Query(150, ge=10, le=2000),
    sort: str = Query("relevance", pattern="^(relevance|newest|oldest)$"),
    limit: int = Query(200, ge=1, le=1000),
    max_matches: int = Query(20, ge=1, le=200),
    client: Optional[str] = Query(None, max_length=64),
):
    """Search chat message/title text server-side.

    Registered BEFORE ``/chats/{chat_id}`` so the literal path segment
    "search" is not captured as a chat id.  Streams chat files one at a
    time (see app/storage/chat_search.search_chats) so the whole history
    is never resident in memory.  ``all_projects=False`` searches strictly
    this project; ``True`` searches every project.

    ``sort`` selects ordering: ``relevance`` (weighted match score),
    ``newest`` or ``oldest`` (by the conversation's last activity).

    At most ``limit`` conversations are returned, each with at most
    ``max_matches`` matching messages, so the response stays small whatever
    the query.  The ``X-Ziya-Search-Total`` header carries the number of
    matching conversations before ``limit``.

    ``client`` identifies one browser page.  A search from a page ends that
    page's earlier search if it is still scanning (409): the sidebar sends
    one per typing pause, and each used to run to completion after the
    browser had stopped waiting for it.
    """
    # Validate the project exists (consistent 404 with other endpoints).
    get_chat_storage(project_id)
    from ..storage.chat_search import SearchCancelled, search_chats
    should_stop = None
    if client:
        mine = next(_search_seq)
        if len(_latest_search) > 256:
            _latest_search.clear()
        _latest_search[client] = mine
        # A cleared registry reads as "not superseded".
        should_stop = lambda: _latest_search.get(client, mine) != mine  # noqa: E731
    stats: dict = {}
    try:
        results = search_chats(
            ziya_home=get_ziya_home(),
            project_id=project_id,
            query=q,
            all_projects=all_projects,
            case_sensitive=case_sensitive,
            max_snippet_length=max_snippet_length,
            sort=sort,
            limit=limit,
            max_matches_per_chat=max_matches,
            stats=stats,
            should_stop=should_stop,
        )
    except SearchCancelled:
        raise HTTPException(status_code=409, detail="superseded by a newer search")
    response = _plain_json_response(results)
    response.headers["X-Ziya-Search-Total"] = str(stats.get("total", 0))
    return response

@router.post("/api/v1/projects/{project_id}/chats", response_model=Chat)
def create_chat(project_id: str, data: ChatCreate):
    """Create a new chat."""
    storage = get_chat_storage(project_id)
    group_storage = get_group_storage(project_id)
    
    # Get default contexts/skills from group or project
    default_context_ids = None
    default_skill_ids = None
    
    if data.groupId:
        group = group_storage.get(data.groupId)
        if group:
            default_context_ids = group.defaultContextIds
            default_skill_ids = group.defaultSkillIds
    
    if default_context_ids is None:
        # Use project defaults
        project_storage = ProjectStorage(get_ziya_home())
        project = project_storage.get(project_id)
        if project:
            default_context_ids = project.settings.defaultContextIds
            default_skill_ids = project.settings.defaultSkillIds
    
    return storage.create(data, default_context_ids, default_skill_ids)

@router.post("/api/v1/projects/{project_id}/chats/bulk-sync")
def bulk_sync_chats(project_id: str, data: ChatBulkSync):
    """
    Bulk upsert chats from frontend (IndexedDB migration).
    For each chat: if it exists on server and server version is newer, skip.
    Otherwise, create or overwrite with the provided data.
    """
    storage = get_chat_storage(project_id)
    
    results = {"created": 0, "updated": 0, "skipped": 0, "errors": []}
    
    # Shadow-copy guard.  The frontend surfaces isGlobal chats from OTHER
    # projects into the sidebar, merges them into IndexedDB, then pushes the
    # whole set back here on the next sync.  Without this guard every such
    # foreign chat gets cloned into the currently-viewed project's dir and
    # re-stamped with THIS project's id — producing cross-project duplicates
    # with divergent groupId/isGlobal (the "reappeared under the wrong global
    # group" / "went missing here" symptom).  A chat belongs to exactly one
    # project: the one named by its own projectId field.  If an incoming chat
    # declares a projectId that is a real, different project, this bulk-sync
    # (bound to project_id) is not its owner and must not write it here.  We
    # skip (not error) so a mixed payload still syncs the chats that DO belong
    # here.  A stale/bogus projectId (owner dir gone) is NOT treated as
    # foreign, so a chat is never stranded.
    ziya_home = get_ziya_home()

    def _is_foreign(cd) -> bool:
        owner = getattr(cd, 'projectId', None)
        if not owner or owner == project_id:
            return False
        return (ziya_home / "projects" / owner / "project.json").exists()

    for chat_data in data.chats:
        # One read-merge-write per chat under the chats-dir lock, so a
        # concurrent message endpoint (or a second server sharing ~/.ziya)
        # cannot interleave between this read and write.
        _lock = ExitStack()
        try:
            _lock.enter_context(chat_record_lock(storage))
            if _is_foreign(chat_data):
                logger.debug(
                    f"bulk-sync[{project_id[:8]}]: skipping foreign chat "
                    f"{chat_data.id} owned by {chat_data.projectId[:8]} "
                    f"(shadow-copy guard)"
                )
                results["skipped"] += 1
                continue
            # Read without retention check — bulk-sync should not trigger
            # deletion of expired chats mid-sync (causes a delete→recreate loop).
            raw = storage._read_json(storage._chat_file(chat_data.id))
            existing = Chat(**raw) if raw else None
            
            if existing:
                # Use _version (frontend's authoritative version counter) for
                # comparison, falling back to lastActiveAt for pre-_version data.
                existing_extra = existing.model_dump()
                incoming_extra = chat_data.model_dump()
                incoming_ver = incoming_extra.get('_version') or chat_data.lastActiveAt or chat_data.lastAccessedAt or 0
                existing_ver = existing_extra.get('_version') or existing.lastActiveAt or 0

                if incoming_ver >= existing_ver:
                    merged = chat_data.model_dump()
                    # Strip persisted empty assistant turns (Bedrock empty-200
                    # poison) from BOTH sides before merging, so the merge
                    # cannot carry a poisoned on-disk turn forward.
                    existing_msgs = storage.strip_empty_assistant_messages(
                        list(raw.get('messages') or [])
                    )
                    incoming_msgs = storage.strip_empty_assistant_messages(merged.get('messages', []))
                    # Merge by message id (app/utils/chat_message_ops.py).
                    # Replaces the count and content-length regression guards:
                    # bulk-sync may add messages and update client-owned
                    # metadata, but can never remove a message or change its
                    # content, so shells and stale copies cannot damage the
                    # record.  Shrinks go through the rewind / message DELETE /
                    # PATCH endpoints.  When the merged list differs from what
                    # the client sent (it missed a server message, or pushed
                    # placeholder ids), the version moves past the client's so
                    # its next pull converges.  See the 2026-09-25 audit in
                    # design/conversation-single-writer.md.
                    merged['messages'], _differs = merge_messages(
                        existing_msgs, incoming_msgs, raw)
                    if _differs:
                        merged['_version'] = max(int(incoming_ver) + 1, int(time.time() * 1000))
                    if merged.get('delegateMeta') is None and existing.delegateMeta is not None:
                        merged['delegateMeta'] = existing.delegateMeta.model_dump() \
                            if hasattr(existing.delegateMeta, 'model_dump') \
                            else existing.delegateMeta
                    # Preserve backend-owned _beads across the frontend round-trip.
                    # The conversation task-tree (beads) is written ONLY by the
                    # backend bead tools onto the chat record's _beads extra field.
                    # The frontend never carries _beads (conversationToServerChat
                    # spreads the IDB conversation, which has no such field), so a
                    # bulk-sync that didn't preserve it would overwrite the chat
                    # file ~2s after every bead write and silently wipe the tree —
                    # the "no threads yet" symptom.  Mirror the delegateMeta guard:
                    # carry the on-disk value forward when the incoming payload
                    # omits it.
                    if not merged.get('_beads') and existing_extra.get('_beads'):
                        merged['_beads'] = existing_extra['_beads']
                    # Message tombstones are server-owned (written only by the
                    # message endpoints).  A client mirror must never clear or
                    # forge them.
                    if raw.get(TOMBSTONE_FIELD) is not None:
                        merged[TOMBSTONE_FIELD] = raw[TOMBSTONE_FIELD]
                    else:
                        merged.pop(TOMBSTONE_FIELD, None)
                    # Handoff fields are SERVER-OWNED on this path, exactly
                    # like _beads: written by the handoff_write tool and the
                    # handoff endpoints (user edits go through PATCH, never
                    # bulk-sync).  The client's copy is a mirror that goes
                    # stale the moment the model merges a draft mid-turn, so
                    # the end-of-turn sync would revert that write if the
                    # incoming value were honoured.  conversationToServerChat
                    # strips them; this guard covers older clients and any
                    # path that spreads a full record.  On-disk always wins.
                    for _hk in ('handoffDraft', 'handoff', 'handedOffTo'):
                        if existing_extra.get(_hk) is not None:
                            merged[_hk] = existing_extra[_hk]
                    # The drafter grant (app/utils/handoff_drafter.py) lets
                    # one conversation write another's draft: on-disk only,
                    # never added or removed by a push.
                    if existing_extra.get('handoffDraftFor') is not None:
                        merged['handoffDraftFor'] = existing_extra['handoffDraftFor']
                    else:
                        merged.pop('handoffDraftFor', None)
                    # spawnedBy is written only by chat_spawn.  It drives the
                    # spawn depth limit and the sidebar's spawned-child glyph,
                    # so a push that omits it (a record minted from a summary)
                    # must not erase it, and a push cannot add it.
                    if existing_extra.get('spawnedBy') is not None:
                        merged['spawnedBy'] = existing_extra['spawnedBy']
                    else:
                        merged.pop('spawnedBy', None)
                    # Bench fields are SERVER-OWNED: ``placements`` is written
                    # only by bench.place, ``loadedMcp`` only by
                    # mcp_ondemand.record_load.  The browser either omits them
                    # (dumped as None) or holds a stale mirror, so taking the
                    # push wholesale wiped an on-hand skill back to its default
                    # a few turns later.  On-disk always wins on update.
                    # ``activeAgent`` (agent_overlay.set_active) is the same:
                    # a push that omits it must not turn the agent off.
                    # So is _modelRemovedFiles (context_remove_file of a
                    # file selected in the window).
                    # So are the context-budget fields
                    # (app/utils/context_budget.py): written only when a
                    # child is spawned or a prompt is assembled.
                    # So is _selectedFiles (app/utils/conversation_selection.py):
                    # written by the selection route and by a turn.
                    # So are additionalFiles and its owner tags
                    # (_modelAddedFiles: context_add_file; _autoAddedFiles /
                    # _autoTrackedFiles: auto_context).  No browser path
                    # writes them; taking the mirror restored every file a
                    # removal or a budget demotion took off the record, with
                    # its owner tag gone, so it came back as a user file that
                    # is never demoted (a spawned child carried 474k tokens
                    # of "user" files nobody had selected).
                    for _sk in ('placements', 'loadedMcp', 'activeAgent',
                                '_modelRemovedFiles', '_inheritedFiles',
                                '_contextHandles', '_fileTouches', '_inheritedRank',
                                '_selectedFiles', 'additionalFiles',
                                '_modelAddedFiles', '_autoAddedFiles', '_autoTrackedFiles',
                                '_scopeExcludedFiles'):
                        if raw.get(_sk) is not None:
                            merged[_sk] = raw[_sk]
                        else:
                            merged.pop(_sk, None)
                    # Lineage fields ARE client-authored (a plain fork stamps
                    # them), so only an OMITTED field is carried forward:
                    # declared on Chat, each dumps as None whether omitted or
                    # cleared, and model_fields_set tells the two apart.  All
                    # of them, not just lineageKind: a window that minted a
                    # fresh local record for a handoff continuation (no
                    # lineage at all) pushed it here and the commit-time
                    # branchedFrom / lineageRootId were nulled, leaving a
                    # continuation the sidebar could neither nest nor number.
                    for _lk in ('lineageKind', 'branchedFrom', 'lineageRootId',
                                'branchedAtMessageIndex', 'branchedFromLabel'):
                        if (_lk not in chat_data.model_fields_set
                                and merged.get(_lk) is None
                                and existing_extra.get(_lk) is not None):
                            merged[_lk] = existing_extra[_lk]
                    # A placeholder never replaces a real title on disk.
                    # Backend writers (context-tool auto-vivify, bead and
                    # handoff writes) re-stamp records with a fresh _version,
                    # so a browser copy can be "newer" while still holding
                    # "New Conversation"; taking it wholesale lost the title
                    # for good.  A real incoming title (a rename) still wins.
                    merged['title'] = merge_title(
                        merged.get('title'), existing_extra.get('title'))
                    # createdAt never moves later.  A browser record with no
                    # createdAt is pushed with its last-accessed time in its
                    # place (conversationToServerChat), so taking the push
                    # wholesale moved the creation time to the latest message.
                    _created = [v for v in (existing_extra.get('createdAt'),
                                            merged.get('createdAt'))
                                if isinstance(v, int) and v > 0]
                    if _created:
                        merged['createdAt'] = min(_created)
                    # Map frontend's folderId to server's groupId FIRST.  The
                    # frontend's authoritative field is folderId; groupId is
                    # absent from its payload.  This must run before the
                    # "preserve existing groupId" guard below, otherwise a
                    # move-to-folder push (folderId=<new>, groupId absent)
                    # gets reverted: the guard sees groupId=None and restores
                    # the previous groupId from disk, then this mapping is
                    # skipped because groupId is no longer None.
                    if merged.get('folderId') and not merged.get('groupId'):
                        merged['groupId'] = merged['folderId']
                    # Preserve existing groupId only when the incoming payload
                    # specified neither groupId nor folderId.  The presence
                    # check must use model_fields_set: after model_dump() an
                    # EXPLICIT null (move-to-root) is indistinguishable from
                    # an absent field, and treating them the same reverted
                    # every move-to-root — the old groupId was restored from
                    # disk on the very push that was meant to clear it, and
                    # read-back (folderId ← groupId) snapped the chat back
                    # into its old folder.  If that folder was global, the
                    # chat also re-inherited global visibility.
                    folder_specified = ('folderId' in chat_data.model_fields_set
                                        or 'groupId' in chat_data.model_fields_set)
                    if (merged.get('groupId') is None and existing.groupId is not None
                            and not folder_specified):
                        merged['groupId'] = existing.groupId
                    storage._write_json(
                        storage._chat_file(chat_data.id),
                        merged
                    )
                    results["updated"] += 1
                else:
                    # The push is older than the record, usually because a
                    # backend writer (handoff_write, bead tools, context
                    # auto-vivify) re-stamped _version after the browser's
                    # last pull.  Its metadata is stale, but it can still
                    # carry messages the server never received -- typically
                    # the assistant reply that only streamed to the browser.
                    # Skipping it left the client re-pushing and losing that
                    # reply every sync cycle while each pull removed it from
                    # screen.  merge_messages never removes or rewrites a
                    # server message and honours tombstones, so take only its
                    # additions; matched messages keep the on-disk copy.
                    existing_msgs = storage.strip_empty_assistant_messages(
                        list(raw.get('messages') or []))
                    incoming_msgs = storage.strip_empty_assistant_messages(
                        chat_data.model_dump().get('messages', []))
                    merged_msgs, _ = merge_messages(existing_msgs, incoming_msgs, raw)
                    on_disk = {m.get('id'): m for m in existing_msgs if m.get('id')}
                    merged_msgs = [on_disk.get(m.get('id'), m) if m.get('id') else m
                                   for m in merged_msgs]
                    if len(merged_msgs) > len(existing_msgs):
                        updated_raw = dict(raw)
                        updated_raw['messages'] = merged_msgs
                        updated_raw['_version'] = max(int(existing_ver) + 1,
                                                      int(time.time() * 1000))
                        storage._write_json(storage._chat_file(chat_data.id), updated_raw)
                        results["updated"] += 1
                    else:
                        results["skipped"] += 1
            else:
                # Create new — apply the same folderId → groupId mapping the
                # update branch uses.  Without this, the first push of a chat
                # the frontend calls `folderId` gets persisted with groupId=null
                # and the chat appears ungrouped until a subsequent update
                # triggers the mapping.  That intermittent "forgets folder on
                # first save" is observationally identical to the class of
                # sync bugs we've been chasing.
                payload = chat_data.model_dump()
                if payload.get('folderId') and not payload.get('groupId'):
                    payload['groupId'] = payload['folderId']
                storage._write_json(storage._chat_file(chat_data.id), payload)
                results["created"] += 1
        except Exception as e:
            results["errors"].append({"id": chat_data.id, "error": str(e)})
        finally:
            _lock.close()
    
    return results
@router.get("/api/v1/projects/{project_id}/chats/{chat_id}", response_model=Chat)
def get_chat(project_id: str, chat_id: str):
    """Get full chat including messages.

    This is a pure read — it does not update any timestamps.
    lastActiveAt is only bumped by actual mutations (add_message, update, bulk-sync).
    """
    storage = get_chat_storage(project_id)
    chat = storage.get(chat_id)
    
    if chat:
        return chat

    # Chat not in this project — resolve via the chat index instead of
    # walking every project's chats directory.  collect_global_chats()
    # read+decrypted every chat file in every project (measured ~349MB
    # across ~1,400 files in 30 projects, ~2.1s per call), and its LRU is
    # capped at 200 entries against far more files, so it thrashes and
    # never warms.  bulk_get_chats already switched to the index for this
    # reason; this mirrors it.
    #
    # The index resolves ANY chat, whereas collect_global_chats returned
    # only effectively-global ones, so the surfacing check is re-applied
    # here rather than dropped: a chat surfaces cross-project if its own
    # isGlobal is set, or its groupId is global in the owning project
    # (own flag or inherited from an ancestor folder).
    ziya_home = get_ziya_home()
    from ..storage import chat_index
    from ..storage.global_items import _all_effective_global_group_ids
    found = chat_index.lookup(ziya_home, chat_id)
    if found is not None:
        owning_pid, owning_path = found
        if owning_pid != project_id:
            owning_chat = get_chat_storage(owning_pid).get(chat_id)
            if owning_chat is not None:
                # Group globalness is resolved across all projects: a global
                # folder is visible everywhere, so a chat can sit in a group
                # whose record lives in a different project than the chat file.
                eff_groups = _all_effective_global_group_ids(ziya_home)
                grp = getattr(owning_chat, "groupId", None)
                if getattr(owning_chat, "isGlobal", False) or (grp is not None and grp in eff_groups):
                    return owning_chat

    raise HTTPException(status_code=404, detail="Chat not found")


@router.get("/api/v1/chats/{chat_id}/locate")
def locate_chat(chat_id: str):
    """Which project owns ``chat_id``, plus enough to label it.

    Backs ``ziya://chat/<id>[/<messageIndex>]`` links (app/utils/ziya_links.py):
    a chat link deliberately carries no project id, because a conversation
    can move between projects, so the browser asks here before switching
    project and opening it.  Resolved through the cross-project chat index,
    the same way chat_read resolves the id the model was given.
    """
    from ..storage import chat_index
    from ..utils.ziya_links import chat_link, parse_ziya_link, project_link
    # Same id shape the link parser accepts; anything path-like is unknown.
    if parse_ziya_link(chat_link(chat_id)) is None:
        raise HTTPException(status_code=404, detail="Chat not found")
    ziya_home = get_ziya_home()
    found = chat_index.lookup(ziya_home, chat_id)
    if found is None:
        # Written by another process since this one built its index.
        chat_index.invalidate()
        found = chat_index.lookup(ziya_home, chat_id)
    if found is None:
        raise HTTPException(status_code=404, detail="Chat not found")
    owning_pid, _path = found
    chat = ChatStorage(get_project_dir(owning_pid)).get(chat_id)
    if chat is None:
        raise HTTPException(status_code=404, detail="Chat not found")
    project = ProjectStorage(ziya_home).get(owning_pid)
    return {
        "conversationId": chat_id,
        "link": chat_link(chat_id),
        "projectId": owning_pid,
        "projectName": project.name if project else None,
        "projectLink": project_link(owning_pid),
        "title": chat.title,
        "messageCount": len(chat.messages or []),
        "folderId": getattr(chat, "groupId", None),
    }


# ── Conversation references (design/conversation-references.md, slice 2) ──
# Thin routes over app.utils.conversation_references; the chat record is
# the store.  The project root is what that module keys the record on.

def _project_root_for(project_id: str) -> str:
    project = ProjectStorage(get_ziya_home()).get(project_id)
    if not project:
        raise HTTPException(status_code=404, detail="Project not found")
    return project.path


class ReferencePin(BaseModel):
    locator: str
    title: Optional[str] = None


@router.get("/api/v1/projects/{project_id}/chats/{chat_id}/references")
def list_chat_references(project_id: str, chat_id: str):
    """Every reference with ``useful`` / ``faded`` flags, pinned first, plus
    the summary counts the context-bar line shows and the current turn."""
    from ..utils.conversation_references import list_references
    out = list_references(chat_id, _project_root_for(project_id))
    if out is None:
        raise HTTPException(status_code=404, detail="Chat not found")
    return out


@router.post("/api/v1/projects/{project_id}/chats/{chat_id}/references")
def pin_chat_reference(project_id: str, chat_id: str, body: ReferencePin):
    """Pin a URL, file, PDF or ``ziya://chat/…`` link to the conversation."""
    from ..utils.conversation_references import pin_reference, infer_kind, KINDS
    root = _project_root_for(project_id)
    if infer_kind(body.locator) not in KINDS:
        raise HTTPException(status_code=400, detail="Not a trackable reference "
                            "(URL, file, PDF or ziya://chat link)")
    ref = pin_reference(chat_id, root, body.locator, title=body.title)
    if ref is None:
        # Trackable kind but refused: scratch path, malformed link, or no chat.
        if ChatStorage(get_project_dir(project_id)).get(chat_id) is None:
            raise HTTPException(status_code=404, detail="Chat not found")
        raise HTTPException(status_code=400, detail="Reference cannot be pinned "
                            "(scratch path or malformed link)")
    return ref


@router.post("/api/v1/projects/{project_id}/chats/{chat_id}/references/{ref_id}/pin")
def promote_chat_reference(project_id: str, chat_id: str, ref_id: str):
    """Promote a picked-up reference to pinned; its uses are kept."""
    from ..utils.conversation_references import promote_reference
    ref = promote_reference(chat_id, _project_root_for(project_id), ref_id)
    if ref is None:
        raise HTTPException(status_code=404, detail="Reference not found")
    return ref


@router.delete("/api/v1/projects/{project_id}/chats/{chat_id}/references/{ref_id}")
def unpin_chat_reference(project_id: str, chat_id: str, ref_id: str):
    from ..utils.conversation_references import unpin_reference
    if not unpin_reference(chat_id, _project_root_for(project_id), ref_id):
        raise HTTPException(status_code=404, detail="Reference not found")
    return {"ok": True}


# ── Automatically added context files (app/utils/auto_context.py) ──
# Files in a conversation's context because it wrote them.  The Files
# panel's "Remove N auto-added" button lists and clears them here; the tab
# has no other view of the chat record's ownership fields.

@router.get("/api/v1/projects/{project_id}/chats/{chat_id}/auto-context")
def get_chat_auto_context(project_id: str, chat_id: str):
    """``{"files": [{"path", "tokens"}], "tokens": total}``."""
    from ..utils.auto_context import list_auto_added
    out = list_auto_added(chat_id, _project_root_for(project_id))
    if out is None:
        raise HTTPException(status_code=404, detail="Chat not found")
    return out


@router.delete("/api/v1/projects/{project_id}/chats/{chat_id}/auto-context")
def clear_chat_auto_context(project_id: str, chat_id: str):
    """Remove every automatically added file from the conversation's
    context.  User-pinned and model-added files are kept."""
    from ..utils.auto_context import clear_auto_added
    out = clear_auto_added(chat_id, _project_root_for(project_id))
    if out is None:
        raise HTTPException(status_code=404, detail="Chat not found")
    return out


# ── The conversation's file selection (design/context-scopes.md, step 4) ──
# What the file tree checks for a conversation: its stored selection plus
# the files on its record.  Thin routes over app.utils.conversation_selection.

class SelectionUpdate(BaseModel):
    files: List[str] = []
    removed: List[str] = []


@router.get("/api/v1/projects/{project_id}/chats/{chat_id}/selection")
def get_chat_selection(project_id: str, chat_id: str):
    """``{"selection": [..] | null, "record": [{"path", "owner"}], "shown": [..]}``."""
    from ..utils.conversation_selection import read_selection
    out = read_selection(chat_id, _project_root_for(project_id))
    if out is None:
        raise HTTPException(status_code=404, detail="Chat not found")
    return out


@router.put("/api/v1/projects/{project_id}/chats/{chat_id}/selection")
def put_chat_selection(project_id: str, chat_id: str, data: SelectionUpdate):
    """Store what a window's tree has checked; ``removed`` are the files
    the user unchecked, which also leave the conversation's record."""
    from ..utils.conversation_selection import write_selection
    out = write_selection(chat_id, _project_root_for(project_id), data.files, data.removed)
    if out is None:
        raise HTTPException(status_code=404, detail="Chat not found")
    return out


class ScopeFilesUpdate(BaseModel):
    scope: str
    files: List[str] = []


@router.put("/api/v1/projects/{project_id}/chats/{chat_id}/scope-files")
def put_chat_scope_files(project_id: str, chat_id: str, data: ScopeFilesUpdate):
    """Replace the files of the conversation's folder (``scope: "folder"``)
    or of the project (``"project"``): every conversation under it gets
    them on its next turn (app/utils/context_scopes.py).  Returns the
    conversation's selection view."""
    from ..utils.conversation_selection import write_scope_files
    try:
        out = write_scope_files(chat_id, _project_root_for(project_id), data.scope, data.files)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    if out is None:
        raise HTTPException(status_code=404, detail="Chat not found")
    return out


@router.get("/api/v1/projects/{project_id}/chats/{chat_id}/context-debug")
def get_chat_context_debug(project_id: str, chat_id: str):
    """Return recorded per-iteration input-token snapshots for a conversation.

    Each entry is the PROVIDER's own reported usage for one agentic-loop
    iteration — not an estimate — so it reflects context growth that happens
    entirely within a turn (tool_use/tool_result accumulation) and is never
    persisted to the chat record itself.  Returns an empty list when nothing
    has been recorded for this conversation yet.

    Deliberately does not validate that chat_id belongs to project_id: the
    snapshot store is keyed only by conversation_id and holds only additive
    diagnostics — there is nothing project-scoped to leak.
    """
    from ..utils.context_debug import get_history, is_enabled
    return {
        "conversation_id": chat_id,
        "iterations": get_history(chat_id),
        "detailed_capture_enabled": is_enabled(),
    }

@router.post("/api/v1/context-debug/config")
def set_context_debug_config(body: dict):
    """Toggle detailed context-debug capture (payload char counts +
    per-iteration disk snapshots).  The always-on in-memory token tier is
    unaffected.

    Body: {"enabled": true|false}.  Persists across restarts; the
    ZIYA_CONTEXT_DEBUG env var, when set, overrides the stored flag at
    read time (but the stored flag is still updated).
    """
    from ..utils.context_debug import is_enabled, set_enabled
    if "enabled" in body:
        set_enabled(bool(body["enabled"]))
    return {"enabled": is_enabled()}

@router.post("/api/v1/projects/{project_id}/chats/bulk-get")
def bulk_get_chats(project_id: str, body: dict):
    """Fetch many chats in a single request.

    Per-request /chats/{id} fetches show ~14ms when isolated but ~900ms
    each under 56-way parallel load — the server's per-request work
    (decryption key derivation, file-lock contention) doesn't amortize
    across parallel HTTP requests.  Bundling N reads into one call lets
    that overhead be paid once, dropping wall time by an order of
    magnitude.

    Body: {"ids": ["chat-id-1", "chat-id-2", ...]}
    Response: {"chats": [Chat, ...], "missing": ["chat-id-3", ...]}

    Missing IDs are returned separately rather than as nulls so the
    client can mark them as confirmed-empty (vs network error).
    """
    ids = body.get("ids") or []
    if not isinstance(ids, list):
        raise HTTPException(status_code=400, detail="ids must be a list")
    if len(ids) > 200:
        raise HTTPException(status_code=400, detail="bulk-get limit is 200 ids per request")

    storage = get_chat_storage(project_id)
    chats: list = []
    missing: list = []
    # First pass: local project storage.
    cross_project_ids: list = []
    for cid in ids:
        chat = storage.get(cid)
        if chat:
            chats.append(chat)
        else:
            cross_project_ids.append(cid)

    # Second pass: resolve cross-project IDs via the chat index.  This
    # replaces the previous `collect_global_chats` walk which scanned
    # every project's chats directory and was the dominant cost in
    # bulk-get (2-3s per request even with concurrency=1).
    if cross_project_ids:
        from app.storage import chat_index
        from app.storage.chats import ChatStorage
        ziya_home = get_ziya_home()
        resolved, idx_missing = chat_index.lookup_many(ziya_home, cross_project_ids)
        # Group resolved IDs by owning project so we hit each project's
        # ChatStorage.get (which uses its own caches and decryption keys
        # correctly) rather than reading raw JSON ourselves.
        by_project: dict[str, list[str]] = {}
        for cid, path in resolved.items():
            owning_pid = path.parent.parent.name  # .../projects/<pid>/chats/<id>.json
            by_project.setdefault(owning_pid, []).append(cid)
        for owning_pid, owning_ids in by_project.items():
            owning_storage = get_chat_storage(owning_pid)
            for cid in owning_ids:
                chat = owning_storage.get(cid)
                if chat:
                    chats.append(chat)
                else:
                    # Index said the file existed but storage couldn't load
                    # it — treat as missing so the client can retry next sync.
                    idx_missing.append(cid)
        missing = idx_missing

    # Full message bodies for up to 200 chats: serialized here, on the
    # handler's worker thread (see _SUMMARY_LIST above).
    return Response(
        content=b"".join((b'{"chats":', _CHAT_LIST.dump_json(chats),
                          b',"missing":', json.dumps(missing).encode("utf-8"), b"}")),
        media_type="application/json")


@router.put("/api/v1/projects/{project_id}/chats/{chat_id}", response_model=Chat)
def update_chat(project_id: str, chat_id: str, data: ChatUpdate):
    """Update chat metadata."""
    storage = get_chat_storage(project_id)
    chat = storage.update(chat_id, data)
    
    if not chat:
        raise HTTPException(status_code=404, detail="Chat not found")
    
    return chat


@router.post("/api/v1/projects/{project_id}/chats/{chat_id}/global")
def set_chat_global(project_id: str, chat_id: str, body: dict):
    """Atomically set a chat's isGlobal flag.

    Single source of truth for the global flag.  Frontend calls this
    instead of toggling locally and relying on bulk-sync; this gives
    the toggle immediate, durable, race-free semantics.
    """
    is_global = bool(body.get("isGlobal", False))
    storage = get_chat_storage(project_id)
    from ..utils.project_change_note import build_project_change_message
    project = ProjectStorage(get_ziya_home()).get(project_id)
    written: dict = {}

    def _flip(raw: dict) -> bool:
        # Record a real flip in the transcript; a repeat of the same value
        # (including the move path clearing an already-cleared flag) adds nothing.
        if bool(raw.get("isGlobal")) != is_global:
            raw.setdefault("messages", []).append(build_project_change_message(
                "global_on" if is_global else "global_off", project))
        raw["isGlobal"] = is_global
        written["raw"] = raw
        return True

    # Read, flipped and written under the record lock, so a message posted
    # meanwhile is kept.  edit_record moves _version and lastActiveAt on, so
    # the next sync wins over any in-flight bulk-sync that doesn't carry the
    # new flag.
    if edit_record(storage, storage._chat_file(chat_id), _flip) is None:
        raise HTTPException(status_code=404, detail="Chat not found")
    raw = written["raw"]
    logger.info(f"set_chat_global[{project_id[:8]}] {chat_id[:8]} -> {is_global}")
    # Invalidate both summary caches keyed by this file's path.  The
    # ChatStorage.list_summaries cache lives in app/storage/chats.py;
    # the cross-project global-summary cache lives in
    # app/storage/global_items.py.  Both are mtime-self-healing, but
    # popping is cheap and gives immediate consistency for the next read.
    try:
        path_str = str(storage._chat_file(chat_id))
        from app.storage.chats import _summary_cache as _chats_cache
        from app.storage.global_items import _summary_cache as _global_cache
        _chats_cache.pop(path_str, None)
        _global_cache.pop(path_str, None)
    except (ImportError, KeyError, TypeError):
        pass  # Cache modules not loaded or key absent
    return Chat(**raw)


# ── Retention policy endpoint ────────────────────────────────────────

@router.get("/api/v1/retention-policy")
def get_retention_policy():
    """
    Return the effective data retention policy.

    The frontend uses this to purge expired conversations from IndexedDB
    and to display retention notices to the user.
    """
    from app.plugins.data_retention import get_retention_enforcer

    enforcer = get_retention_enforcer()
    policy = enforcer.policy

    ttl_seconds = policy.get_ttl_seconds("conversation_data")

    return {
        "conversation_data_ttl_seconds": ttl_seconds,
        "conversation_data_ttl_days": (
            ttl_seconds / 86400.0 if ttl_seconds is not None else None
        ),
        "policy_reason": policy.policy_reason,
        "has_retention_policy": ttl_seconds is not None,
    }

@router.delete("/api/v1/projects/{project_id}/chats/{chat_id}")
async def delete_chat(project_id: str, chat_id: str):
    """Delete a chat and every conversation spawned under it, at any depth
    (``spawn_supervisor.delete_tree``).  Forks and handoff continuations
    are kept."""
    from ..utils import spawn_supervisor
    storage = get_chat_storage(project_id)

    deleted = await spawn_supervisor.delete_tree(chat_id, storage)
    if chat_id not in deleted:
        raise HTTPException(status_code=404, detail="Chat not found")

    return {"deleted": True, "deletedIds": deleted}


class ChatMoveBody(BaseModel):
    model_config = {"extra": "forbid"}
    targetProjectId: str


@router.post("/api/v1/projects/{project_id}/chats/{chat_id}/move")
def move_chat(project_id: str, chat_id: str, body: ChatMoveBody):
    """Move a chat to another project in one server-side step.

    Supersedes the client's bulk-sync-to-target + DELETE-from-source pair
    (see ``ChatStorage.move_to`` for why that pair lost data).  400 for a
    same-project move (folder moves go through bulk-sync's ``folderId``),
    404 when either project or the chat is missing.  Task bindings stay
    under this project with the card and run they reference; GET
    /task-bindings finds them from the chat's new home.  A ``system`` note
    naming both projects and their root directories is appended to the
    record and returned as ``note`` (app/utils/project_change_note.py).
    """
    if body.targetProjectId == project_id:
        raise HTTPException(status_code=400, detail="Target is the source project")
    source = get_chat_storage(project_id)
    target = get_chat_storage(body.targetProjectId)
    from ..utils.project_change_note import build_project_change_message
    projects = ProjectStorage(get_ziya_home())
    note = build_project_change_message(
        "moved", projects.get(project_id), projects.get(body.targetProjectId))
    with chat_record_lock(source):
        moved = source.move_to(chat_id, target, body.targetProjectId, note=note)
    if moved is None:
        raise HTTPException(status_code=404, detail="Chat not found")
    logger.info(f"Moved chat {chat_id[:8]} from project {project_id[:8]} to {body.targetProjectId[:8]}")
    return {"moved": True, "chatId": chat_id, "projectId": body.targetProjectId, "note": note}

@router.post("/api/v1/projects/{project_id}/chats/{chat_id}/messages", response_model=Chat)
def add_message(project_id: str, chat_id: str, message_data: Message):
    """Add a message to a chat."""
    storage = get_chat_storage(project_id)
    
    # Generate ID if not provided
    if not message_data.id:
        message_data.id = str(uuid.uuid4())
    
    chat = storage.add_message(chat_id, message_data)
    if not chat:
        raise HTTPException(status_code=404, detail="Chat not found")
    
    return chat


class ChatPostBody(BaseModel):
    model_config = {"extra": "forbid"}
    sourceChatId: str
    text: str
    mode: str = "context"


@router.post("/api/v1/chats/{chat_id}/posts")
async def post_to_chat_endpoint(chat_id: str, body: ChatPostBody):
    """Post a message from ``sourceChatId`` into ``chat_id`` (any project).

    ``async`` because a ``submit`` post is delivered through the feedback
    queue, which must be touched on the event loop; the disk work inside
    ``post_to_chat`` runs under ``asyncio.to_thread``.
    See design/conversation-post.md.
    """
    from ..utils.chat_post import ChatPostError, post_to_chat
    try:
        return await post_to_chat(body.sourceChatId, chat_id, body.text, body.mode)
    except ChatPostError as e:
        raise HTTPException(status_code=e.status, detail=str(e))


@router.get("/api/v1/supervisor/paused")
def paused_conversations_endpoint():
    """The conversations this server holds paused (Pause children / Pause
    all), for the sidebar: a row whose children are paused says so, and its
    menu offers Resume.  In memory; reads no record."""
    from ..utils import spawn_supervisor
    return {"paused": spawn_supervisor.paused_ids()}


@router.get("/api/v1/chats/{chat_id}/supervisor/wait")
def child_wait_endpoint(chat_id: str):
    """Read-only composer status; no supervisor actions.  ``tree`` is what
    each conversation under this one is doing and when it last did anything
    (app/utils/spawn_digest.py; a child's record is read at most once),
    null when it waits on none."""
    from ..utils.spawn_join import wait_status
    from ..utils import spawn_digest
    body = wait_status(chat_id)
    try:
        body["tree"] = spawn_digest.digest(chat_id)
    except Exception:  # noqa: BLE001 -- the count is still worth showing
        body["tree"] = None
    return body


@router.post("/api/v1/chats/{chat_id}/supervisor/resume-outage")
async def resume_outage_endpoint(chat_id: str):
    """The button on the supervisor's outage notice: check the credentials
    and, if they are valid, restart every conversation of ``chat_id``'s
    tree that is waiting on an outage probe (design/spawn-supervisor.md,
    "Outages").  200 with ``verified: false`` when they are still invalid."""
    from ..utils import spawn_supervisor
    try:
        return await spawn_supervisor.resume_outage(chat_id, caller="user")
    except spawn_supervisor.ResumeError as e:
        raise HTTPException(status_code=404, detail=str(e))


@router.post("/api/v1/chats/{chat_id}/supervisor/children/{action}")
async def children_action_endpoint(chat_id: str, action: str):
    """The Pause all / Resume all / Stop all controls on the composer's
    wait line: hold, release or stop every conversation under ``chat_id``
    (design/spawn-supervisor.md, "Pause, stop and delete")."""
    from ..utils import spawn_supervisor
    fn = {"pause": spawn_supervisor.pause_children,
          "resume": spawn_supervisor.resume_children,
          "stop": spawn_supervisor.stop_children}.get(action)
    if fn is None:
        raise HTTPException(status_code=404, detail="action must be pause, resume or stop")
    try:
        return await fn(chat_id, caller="user")
    except spawn_supervisor.ChildrenError as e:
        raise HTTPException(status_code=409, detail=str(e))


@router.get("/api/v1/priority")
def priority_status_endpoint(conversation: Optional[str] = None):
    """The priority hold as the composer shows it (app/utils/priority_hold.py):
    who has it, and for ``conversation`` whether it has it, waits, and how
    much other work a hold would stop."""
    from ..utils import priority_hold
    return priority_hold.status(conversation)


@router.post("/api/v1/chats/{chat_id}/priority/{action}")
async def priority_action_endpoint(chat_id: str, action: str):
    """Hold other work / Release under the composer.  ``claim`` gives
    ``chat_id`` priority: every other turn waits before its next model
    call.  ``share`` adds ``chat_id`` to the conversations that have
    priority and ``leave`` takes it out again; neither lets held work go.
    ``release`` ends the hold, whichever conversations have it.

    The claim takes the hold without waiting on the loop's default
    executor: on the busy server the hold is for, every worker can be
    occupied.  The owner's title is read afterwards (``label_later``)."""
    from ..utils import priority_hold
    actions = {"claim": priority_hold.claim, "share": priority_hold.share,
               "leave": priority_hold.leave}
    if action in actions:
        actions[action](chat_id)
        now = priority_hold.status()
        if now["owner"] and not now["label"]:
            priority_hold.label_later(now["owner"])
    elif action == "release":
        priority_hold.release()
    else:
        raise HTTPException(status_code=404,
                            detail="action must be claim, share, leave or release")
    return priority_hold.status(chat_id)


@router.post("/api/v1/chats/{chat_id}/supervisor/branch/{action}")
async def branch_action_endpoint(chat_id: str, action: str):
    """Pause / Resume / Stop / Delete on a row of the wait line's tree:
    ``chat_id`` is that row's conversation, and the action reaches it and
    every conversation under it."""
    from ..utils import spawn_supervisor
    try:
        if action == "delete":
            return await spawn_supervisor.delete_branch(chat_id, caller="user")
        fn = {"pause": spawn_supervisor.pause_children,
              "resume": spawn_supervisor.resume_children,
              "stop": spawn_supervisor.stop_children}.get(action)
        if fn is None:
            raise HTTPException(status_code=404,
                                detail="action must be pause, resume, stop or delete")
        return await fn(chat_id, caller="user", include_self=True)
    except spawn_supervisor.ChildrenError as e:
        raise HTTPException(status_code=409, detail=str(e))


# ── Message-level operations ───────────────────────────────────────
#
# The explicit shrink/edit intents bulk-sync can no longer express (it merges
# by id and never removes a message).  Logic lives in
# app/utils/chat_message_ops.py; these handlers only lock, load, apply, save.

class MessageLocatorBody(BaseModel):
    """Identifies a message.  The path id (or ``messageId``) is authoritative;
    the other fields are the fallback for a legacy message the browser holds
    without the server's id (see ``chat_message_ops.locate_message``)."""
    model_config = {"extra": "forbid"}
    messageId: Optional[str] = None
    index: Optional[int] = None
    role: Optional[str] = None
    contentHead: Optional[str] = None
    contentLength: Optional[int] = None


class RewindBody(MessageLocatorBody):
    text: Optional[str] = None
    images: Optional[List[Any]] = None


class MessagePatchBody(MessageLocatorBody):
    content: Optional[str] = None
    images: Optional[List[Any]] = None


_LOCATOR_KEYS = {"messageId", "index", "role", "contentHead", "contentLength"}


def _locator(body: Optional[MessageLocatorBody], path_id: Optional[str] = None) -> dict:
    loc = body.model_dump(include=_LOCATOR_KEYS) if body is not None else {}
    # "_" in the path means "no id; use the body's fallback fields".
    if path_id and path_id != "_":
        loc["messageId"] = path_id
    return loc


def _apply_message_op(project_id: str, chat_id: str, op) -> dict:
    storage = get_chat_storage(project_id)
    with chat_record_lock(storage):
        raw = storage._read_json(storage._chat_file(chat_id))
        if not raw:
            raise HTTPException(status_code=404, detail="Chat not found")
        try:
            out = op(raw)
        except MessageOpError as e:
            raise HTTPException(status_code=e.status, detail=str(e))
        storage._write_json(storage._chat_file(chat_id), raw)
    try:
        from ..storage import chat_index
        chat_index.on_chat_written(chat_id, project_id)
    except Exception as e:
        logger.debug(f"message op: chat_index update skipped: {e}")
    return {"ok": True, **out}


@router.post("/api/v1/projects/{project_id}/chats/{chat_id}/rewind")
def rewind_chat(project_id: str, chat_id: str, body: RewindBody):
    """Drop every message after a human message, optionally replacing its
    text/images: the resubmit and edit-and-resubmit intent.  The client then
    starts the turn; the turn endpoint (Turn authorship, step 3) will do both
    in one call."""
    kw = {"text": body.text}
    if "images" in body.model_fields_set:
        kw["images"] = body.images
    return _apply_message_op(project_id, chat_id,
                             lambda raw: _op_rewind(raw, _locator(body), **kw))


@router.delete("/api/v1/projects/{project_id}/chats/{chat_id}/messages/{message_id}")
def delete_chat_message(project_id: str, chat_id: str, message_id: str,
                        body: Optional[MessageLocatorBody] = Body(None)):
    """Delete one message.  Pass ``_`` as the id with a locator body for a
    legacy message whose server id the client does not know."""
    return _apply_message_op(project_id, chat_id,
                             lambda raw: _op_delete(raw, _locator(body, message_id)))


@router.patch("/api/v1/projects/{project_id}/chats/{chat_id}/messages/{message_id}")
def patch_chat_message(project_id: str, chat_id: str, message_id: str,
                       body: MessagePatchBody):
    """Edit a message in place (no truncation)."""
    kw = {"content": body.content}
    if "images" in body.model_fields_set:
        kw["images"] = body.images
    return _apply_message_op(project_id, chat_id,
                             lambda raw: _op_patch(raw, _locator(body, message_id), **kw))


# ── Timestamp repair ───────────────────────────────────────────────

@router.post("/api/v1/projects/{project_id}/chats/repair-timestamps")
def repair_timestamps(project_id: str, dry_run: bool = Query(True)):
    """
    Repair inflated lastActiveAt / lastAccessedAt / _version timestamps.

    The touch-on-read bug caused these to jump to "now" whenever the sync
    loop fetched a conversation.  This endpoint resets them to the latest
    message timestamp in any chat where the gap exceeds 1 hour.

    Runs as dry_run=true by default; pass dry_run=false to apply.
    """
    THRESHOLD_MS = 3600 * 1000  # 1 hour

    storage = get_chat_storage(project_id)
    if not storage.chats_dir.exists():
        return {"scanned": 0, "repaired": 0, "repairs": []}

    repaired = 0
    scanned = 0
    repairs = []

    for chat_file in storage.chats_dir.glob("*.json"):
        if chat_file.name.startswith("_"):
            continue
        scanned += 1

        data = storage._read_json(chat_file)
        if not data:
            continue

        messages = data.get("messages", [])
        if not messages:
            continue

        last_msg_ts = max(
            m.get("_timestamp", m.get("timestamp", 0)) for m in messages
        )
        if last_msg_ts == 0:
            continue

        changed = False
        fixed_fields = []
        for field in ("lastActiveAt", "lastAccessedAt", "_version"):
            val = data.get(field, 0) or 0
            if (val - last_msg_ts) > THRESHOLD_MS:
                fixed_fields.append(field)
                data[field] = last_msg_ts
                changed = True

        if changed:
            title = (data.get("title") or "Untitled")[:60]
            repairs.append({"id": data.get("id"), "title": title, "fields": fixed_fields})
            if not dry_run:
                storage._write_json(chat_file, data)
            repaired += 1

    return {"scanned": scanned, "repaired": repaired, "dry_run": dry_run, "repairs": repairs}


# ── Cross-project chat integrity ─────────────────────────────────────

@router.get("/api/v1/chat-integrity")
def get_chat_integrity():
    """Report cross-project chat shadow copies (read-only).

    Scans every project for chat ids that appear in more than one project
    directory — the shadow-copy corruption the bulk-sync guard now prevents.
    Returns the chosen canonical copy and every shadow per duplicated id so a
    human can eyeball the canonical choices before reconciling.  Never
    mutates anything.
    """
    from app.utils.chat_integrity import scan_chat_integrity, report_dict
    dup_sets = scan_chat_integrity(get_ziya_home())
    return report_dict(dup_sets)


@router.post("/api/v1/chat-integrity/reconcile")
def reconcile_chat_integrity_endpoint(dry_run: bool = Query(True)):
    """Reconcile cross-project chat shadow copies.

    Keeps the canonical copy of each duplicated chat, salvages any grouping/
    global metadata a shadow retained but the canonical copy lost, then
    removes the shadow files.  Defaults to dry_run=true (reports what WOULD
    happen without writing); pass dry_run=false to apply.
    """
    from app.utils.chat_integrity import reconcile_chat_integrity
    return reconcile_chat_integrity(get_ziya_home(), dry_run=dry_run)