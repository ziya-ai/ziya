"""chat_spawn: a conversation's model starts child conversations
(design/model-spawned-subthreads.md).

Each child is what the user gets by forking the parent, typing an
instruction and pressing Enter: a record of an existing kind, one human
message, and a turn (``server_turn.start_server_turn``).  All turns start
together.

  small parent  -> a fork (the record ``chat_fork`` writes)
  large parent  -> a handoff-style child (the record a handoff commit
                   writes), except that the parent is NOT marked
                   ``handedOffTo``: it stays live and has N such children

"Large" is the parent's last assembled turn exceeding ``HANDOFF_RATIO`` of
the child model's context window; ``context`` per item overrides it.

One difference from ``chat_fork``, on purpose: the copy ends at the last
ANSWERED point.  The parent's record, at the moment its model calls this,
ends with the request that led to the spawn (and, for a server-started
parent turn, that turn's partial save).  The instruction takes that place;
two human messages in a row is not something every provider accepts.

Nothing is created when a call is refused.
"""
from __future__ import annotations

import asyncio
import copy
import os
import threading
import time
import uuid
from collections import OrderedDict
from typing import Any, Callable, Dict, List, Optional, Tuple

from app.utils.logging_utils import logger

MAX_ITEMS = 16
MAX_DEPTH = 3                 # spawned levels below the first spawning conversation
MAX_RUNNING = 32              # spawned turns running at once per lineage root
# For a reporting spawn from an exhaustive turn (design/research-modes.md).
EXHAUSTIVE_MAX_DEPTH = 5
EXHAUSTIVE_MAX_RUNNING = 64
HANDOFF_RATIO = 0.4
MAX_TITLE_CHARS = 200
MAX_INSTRUCTION_CHARS = 100_000
CONTEXT_MODES = ("auto", "full", "handoff")
# Start order under contention (chat_spawn item ``priority``).  Order only:
# a running turn is never stopped for a queued one.
PRIORITIES = ("high", "normal", "low")
_PRIORITY_RANK = {p: n for n, p in enumerate(PRIORITIES)}
SPAWNED_BY_FIELD = "spawnedBy"

_HUMAN = ("human", "user")


class ChatSpawnError(ValueError):
    """The spawn call was refused; nothing was created."""


# ── the spawning window's file selection ──────────────────────────────────
# A server-started turn has no window to take a file selection from, so the
# children get the selection of the turn that spawned them.  stream_chunks
# records it per conversation at the start of every turn.

_turn_files: "OrderedDict[str, List[str]]" = OrderedDict()
_TURN_FILES_MAX = 256


_server_turns: set = set()


def note_turn_files(conversation_id: Optional[str], files: Any,
                    server_started: Optional[bool] = None) -> None:
    """Remember the file selection a turn was sent with.

    A server-started turn carries no selection.  It must not replace the
    one a window last sent: a parent resumed by its children's join would
    otherwise give a second round of children nothing.  ``stream_chunks``
    passes ``server_started``; the prompt builder's call (no flag) follows
    what ``stream_chunks`` said for that conversation.
    """
    if not conversation_id:
        return
    if server_started is True:
        if len(_server_turns) > 4096:
            _server_turns.clear()
        _server_turns.add(conversation_id)
        return
    if server_started is False:
        _server_turns.discard(conversation_id)
    elif conversation_id in _server_turns:
        return
    paths = [f for f in (files or []) if isinstance(f, str) and f]
    _turn_files.pop(conversation_id, None)
    _turn_files[conversation_id] = paths
    while len(_turn_files) > _TURN_FILES_MAX:
        _turn_files.popitem(last=False)


def turn_files(conversation_id: Optional[str]) -> List[str]:
    return list(_turn_files.get(conversation_id or "", []))


def is_server_turn(conversation_id: Optional[str]) -> bool:
    """Whether the conversation's current (or last) turn was started by the
    server, as ``stream_chunks`` reported it to ``note_turn_files``."""
    return bool(conversation_id) and conversation_id in _server_turns


def transfer_root(old_id: str, new_id: str) -> None:
    """An automatic handoff (app/utils/auto_handoff.py): the continuation
    of a spawned conversation counts against the running-turn cap in its
    place."""
    root = _spawned_root.get(old_id)
    if root:
        _spawned_root[new_id] = root


# ── limits ────────────────────────────────────────────────────────────────

# The running-turn cap is a limit on how many spawned turns of one lineage
# RUN at once, not on how many children may exist.  A call that would pass
# it is not refused: every child is created, as many as fit are started,
# and the rest wait in ``_queue`` and are started as running turns end
# (``drain_queue``).  A queued child holds no slot, so a tree whose every
# slot is taken always frees one.

# child conversation id -> lineage root id.  Kept after the child's turn
# ends, so a turn started in it later (a supervisor restart, a join's wake)
# counts against the cap as well.  In memory.
_SPAWNED_ROOT_MAX = 50_000
_spawned_root: "OrderedDict[str, str]" = OrderedDict()
# Children whose turn is being started: counted as running before the relay
# lists them.
_starting: set = set()
# lineage root id -> the cap its spawns run under.
_root_cap: Dict[str, int] = {}
# child id -> {"root", "parent", "start"}: created, waiting for a slot.
_queue: "OrderedDict[str, Dict[str, Any]]" = OrderedDict()
# Queued children held by a pause (spawn_supervisor.pause_children): each
# keeps its place and is not started while it is held.
_held: set = set()
# child id -> the conversation whose chat_spawn created it.  In memory.
# "Stop all children" uses it to reach children nobody is waiting on.
_spawned_parent: "OrderedDict[str, str]" = OrderedDict()
_admit_lock = threading.Lock()
_drain_lock: Optional[asyncio.Lock] = None
_drain_tasks: set = set()


def running_cap(exhaustive: bool = False) -> int:
    """Spawned turns that may run at once under one lineage root.
    ``ZIYA_SPAWN_MAX_RUNNING`` (a positive integer) replaces both defaults."""
    raw = (os.environ.get("ZIYA_SPAWN_MAX_RUNNING") or "").strip()
    if raw:
        try:
            if int(raw) > 0:
                return int(raw)
        except ValueError:
            pass
        logger.warning(f"ZIYA_SPAWN_MAX_RUNNING={raw!r} is not a positive integer - ignoring")
    return EXHAUSTIVE_MAX_RUNNING if exhaustive else MAX_RUNNING


def _track(child_id: str, root_id: str) -> None:
    _spawned_root.pop(child_id, None)
    _spawned_root[child_id] = root_id
    while len(_spawned_root) > _SPAWNED_ROOT_MAX:
        _spawned_root.popitem(last=False)


def restore_tree(root_id: str, child_ids: List[str], exhaustive: bool = False) -> None:
    """A supervised tree taken over after a restart: its children count
    against the cap again."""
    _root_cap[root_id] = max(_root_cap.get(root_id, 0), running_cap(exhaustive))
    for cid in child_ids:
        _track(cid, root_id)


def queued_count() -> int:
    return len(_queue)


def hold(child_ids: Any) -> None:
    """Queued children among ``child_ids`` are not started until released."""
    _held.update(child_ids)


def release(child_ids: Any) -> None:
    _held.difference_update(child_ids)


def dequeue(child_ids: Any) -> List[str]:
    """Take ``child_ids`` out of the start queue for good; returns the ones
    that were waiting in it."""
    with _admit_lock:
        gone = [cid for cid in child_ids if _queue.pop(cid, None) is not None]
    _held.difference_update(child_ids)
    return gone


def spawned_children(parent_id: Optional[str]) -> List[str]:
    """The conversations chat_spawn created under ``parent_id`` since this
    server started, whether or not anyone waits on them."""
    return [cid for cid, pid in list(_spawned_parent.items()) if pid == parent_id]


def has_slot(conversation_id: Optional[str], active_ids: Optional[List[str]] = None) -> bool:
    """Whether a turn may be started in ``conversation_id`` now.  Always
    true for a conversation that was not spawned (a lineage root)."""
    root = _spawned_root.get(conversation_id or "")
    if not root:
        return True
    return running_for_root(root, active_ids) < _root_cap.get(root, running_cap())


def _reset_for_tests() -> None:
    global _drain_lock
    _turn_files.clear()
    _server_turns.clear()
    _spawned_root.clear()
    _starting.clear()
    _root_cap.clear()
    _queue.clear()
    _held.clear()
    _spawned_parent.clear()
    _drain_lock = None
    from app.utils import spawn_join
    spawn_join._reset_for_tests()


def spawn_depth(raw: Dict[str, Any], load: Callable[[str], Optional[Dict[str, Any]]]) -> int:
    """How many spawned levels ``raw`` is below the first conversation that
    spawned.  Hand-made forks and handoffs in between do not count."""
    depth, seen, cur = 0, set(), raw
    while cur and cur.get(SPAWNED_BY_FIELD) and cur.get("id") not in seen and depth < 64:
        seen.add(cur.get("id"))
        depth += 1
        cur = load(cur[SPAWNED_BY_FIELD])
    return depth


def running_for_root(root_id: str, active_ids: Optional[List[str]] = None) -> int:
    if active_ids is None:
        from app.agents import chat_turn_relay
        active_ids = chat_turn_relay.active_conversation_ids()
    live = set(active_ids) | _starting
    # A turn waiting at the priority gate (priority_hold) makes no model
    # call, so it takes no slot: counted, the held siblings of a spawned
    # conversation that has priority filled the cap and its own children
    # were never started.  When the hold ends those turns go on, and the
    # lineage can be over its cap until some of them end.
    try:
        from app.utils import priority_hold
        live -= priority_hold.waiting_ids()
    except Exception as exc:  # noqa: BLE001 -- count them: the cap errs low
        logger.debug(f"⑂ CHAT_SPAWN: priority waiters unknown: {exc!r}")
    return sum(1 for cid, r in list(_spawned_root.items()) if r == root_id and cid in live)


async def _start_queued(child_id: str, entry: Dict[str, Any]) -> bool:
    error = ""
    try:
        started = entry["start"](child_id, {"kind": "spawn", "parentId": entry["parent"]})
        if asyncio.iscoroutine(started):
            await started
    except Exception as exc:  # noqa: BLE001 -- the supervisor restarts it
        logger.warning(f"⑂ CHAT_SPAWN: could not start queued child {child_id[:8]}: {exc!r}")
        error = str(exc) or repr(exc)
    finally:
        _starting.discard(child_id)
    from app.utils import spawn_join
    spawn_join.note_started(child_id, error)
    return not error


async def drain_queue(active_ids: Optional[Callable[[], List[str]]] = None) -> List[str]:
    """Start the queued children a slot is free for, highest priority and
    then oldest first.  Returns the ids whose turn was started.  Called when a turn
    ends (spawn_supervisor.note_turn_end), at the end of a supervisor pass,
    and by the sweep."""
    global _drain_lock
    if not _queue:
        return []
    if _drain_lock is None:
        _drain_lock = asyncio.Lock()
    async with _drain_lock:
        live = active_ids() if active_ids else None
        counts: Dict[str, int] = {}
        batch = []
        from app.utils import priority_hold
        with _admit_lock:
            # Highest priority first; sorted is stable, so oldest first
            # within a priority.
            for cid, entry in sorted(_queue.items(),
                                     key=lambda kv: kv[1].get("rank", _PRIORITY_RANK["normal"])):
                if cid in _held:               # paused: keeps its place
                    continue
                # Another conversation has priority (priority_hold): it
                # keeps its place too.  Its lineage decides, never the
                # context of whoever drains.
                if priority_hold.should_wait(cid, launcher=None):
                    continue
                root = entry["root"]
                if root not in counts:
                    counts[root] = running_for_root(root, live)
                if counts[root] >= _root_cap.get(root, running_cap()):
                    continue
                counts[root] += 1
                _queue.pop(cid, None)
                _track(cid, root)
                _starting.add(cid)
                batch.append((cid, entry))
        if not batch:
            return []
        ok = await asyncio.gather(*(_start_queued(cid, e) for cid, e in batch))
        started = [cid for (cid, _e), good in zip(batch, ok) if good]
        logger.info(f"⑂ CHAT_SPAWN: started {len(started)} queued child(ren); "
                    f"{len(_queue)} still queued")
        return started


def request_drain() -> None:
    """Drain soon, from any context.  Never raises."""
    if not _queue:
        return
    try:
        import contextvars
        loop = asyncio.get_running_loop()
        # An empty context: the caller's is some conversation's turn.
        task = loop.create_task(drain_queue(), context=contextvars.Context())
        _drain_tasks.add(task)
        task.add_done_callback(_drain_tasks.discard)
    except RuntimeError:
        pass


# ── fork or handoff-style ─────────────────────────────────────────────────

def measure_parent(parent: Dict[str, Any], model: Optional[str]) -> Tuple[int, int]:
    """``(tokens, limit)``: the parent's size and the child model's window.

    Tokens are what the parent's last turn was assembled at (system prompt,
    files and history: what a fork would send again), else an estimate from
    the record.  0 for the limit means unknown.
    """
    from app.utils.handoff_prelude import get_context_pressure_detail
    tokens = limit = 0
    hit = get_context_pressure_detail(parent.get("id"))
    if hit:
        tokens, limit = hit
    else:
        try:
            from app.utils.context_debug import estimate_payload_tokens
            chars = sum(len(m.get("content") or "") for m in (parent.get("messages") or [])
                        if isinstance(m, dict) and not m.get("muted")
                        and isinstance(m.get("content"), str))
            tokens = int(estimate_payload_tokens(chars))
        except Exception as e:  # noqa: BLE001 -- an estimate must not stop a spawn
            logger.debug(f"chat_spawn: size estimate failed: {e}")
    if model or not limit:
        try:
            from app.agents.models import ModelManager
            from app.config.env_registry import ziya_env
            from app.utils.model_override import resolve_override_endpoint
            endpoint = (resolve_override_endpoint(model) if model else None) or ziya_env("ZIYA_ENDPOINT")
            cfg = ModelManager.get_model_config(endpoint, model or ModelManager.get_model_alias()) or {}
            limit = int(cfg.get("token_limit") or limit or 0)
        except Exception as e:  # noqa: BLE001
            logger.debug(f"chat_spawn: model window lookup failed: {e}")
    return int(tokens), int(limit)


def choose_kind(context: str, tokens: int, limit: int) -> str:
    """'fork' or 'handoff'."""
    if context == "full":
        return "fork"
    if context == "handoff":
        return "handoff"
    return "handoff" if limit > 0 and tokens > HANDOFF_RATIO * limit else "fork"


def _validate_model(model: Optional[str]) -> Optional[str]:
    if not model:
        return None
    from app.config.env_registry import ziya_env
    from app.utils.model_override import validate_model_override
    return validate_model_override(model, ziya_env("ZIYA_ENDPOINT"))


# ── records ───────────────────────────────────────────────────────────────

def answered_prefix(messages: List[Any]) -> List[Any]:
    """The transcript up to its last answered point: without a trailing
    partial save of a turn still running, and without trailing human
    messages nothing has answered."""
    out = [m for m in (messages or []) if isinstance(m, dict)]
    while out:
        last = out[-1]
        if last.get("muted"):
            break
        role = last.get("role")
        if role == "assistant" and last.get("turnStatus") == "streaming":
            out.pop()
        elif role in _HUMAN:
            out.pop()
        else:
            break
    return out


def _instruction_message(instruction: str, now: int) -> Dict[str, Any]:
    return {"id": str(uuid.uuid4()), "role": "human", "content": instruction,
            "timestamp": now, "_timestamp": now}


def _common(child: Dict[str, Any], parent: Dict[str, Any], item: Dict[str, Any],
            files: List[str], now: int) -> Dict[str, Any]:
    # What the child inherits (design/context-scopes.md): the files named
    # for it and the parent's user files, as content it owns as
    # ``inherited`` (budgeted and demotable, unlike a user file); the files
    # the parent's model added or the parent wrote, as one-line handles.
    # Copying everything as content made the set grow at every level.
    from app.utils import context_budget
    from app.utils.conversation_references import turn_index
    context_budget.apply_inheritance(child, context_budget.inherit_for_child(
        parent, files, item.get("files") or [], turn_index(child.get("messages"))))
    # The child's context is what it inherited.  An empty stored selection
    # keeps the first window that types into it from adding its own.
    from app.utils.conversation_selection import FIELD as _SELECTION_FIELD
    child[_SELECTION_FIELD] = []
    child[SPAWNED_BY_FIELD] = parent["id"]
    if item.get("model"):
        child["modelPreference"] = item["model"]
    child["messages"].append(_instruction_message(item["instruction"], now))
    return child


def build_fork_child(parent: Dict[str, Any], project_id: str, item: Dict[str, Any],
                     files: List[str], now: int) -> Dict[str, Any]:
    from app.mcp.tools.conversation_organize_tools import _fork_lineage
    group = parent.get("groupId") or parent.get("folderId")
    child = copy.deepcopy(parent)
    child.update({
        "id": str(uuid.uuid4()),
        "title": item["title"],
        "groupId": group, "folderId": group,
        "projectId": parent.get("projectId") or project_id,
        "createdAt": now, "lastActiveAt": now, "lastAccessedAt": now, "_version": now,
        "hasUnreadResponse": False, "isActive": True,
        **_fork_lineage(parent),
    })
    child.pop("_isShell", None)
    child.pop("_fullMessageCount", None)
    child["messages"] = answered_prefix(child.get("messages") or [])
    return _common(child, parent, item, files, now)


# Conversation settings a continuation takes from its source: model and
# research mode, the conversation's own skill and MCP placements, the
# on-demand servers it has loaded, and its agent.  Both handoff paths use
# this list (build_handoff_child, app/api/handoff.py commit_handoff).
INHERITED_PREFERENCES = ("modelPreference", "researchPreference",
                         "placements", "loadedMcp", "activeAgent")


def build_handoff_child(parent: Dict[str, Any], project_id: str, item: Dict[str, Any],
                        files: List[str], document: str, now: int) -> Dict[str, Any]:
    from app.utils.handoff_prelude import DRAFT_FIELD, HANDOFF_FIELD, LINEAGE_KIND_HANDOFF
    draft = parent.get(DRAFT_FIELD) if isinstance(parent.get(DRAFT_FIELD), dict) else {}
    child: Dict[str, Any] = {
        "id": str(uuid.uuid4()),
        "title": item["title"],
        "messages": [],
        "createdAt": now, "lastActiveAt": now, "lastAccessedAt": now, "_version": now,
        "projectId": parent.get("projectId") or project_id,
        "folderId": parent.get("folderId"), "groupId": parent.get("groupId"),
        "isActive": True, "hasUnreadResponse": False,
        "isGlobal": bool(parent.get("isGlobal")),
        "contextIds": parent.get("contextIds") or [],
        "skillIds": parent.get("skillIds") or [],
        "additionalPrompt": parent.get("additionalPrompt"),
        "branchedFrom": parent["id"],
        "lineageKind": LINEAGE_KIND_HANDOFF,
        "lineageRootId": parent.get("lineageRootId") or parent["id"],
        HANDOFF_FIELD: {
            "document": document,
            "generatedAt": draft.get("generatedAt") or now,
            "editedAt": None,
            "sourceMessageCount": len(parent.get("messages") or []),
            "tokenEstimate": max(1, len(document) // 4),
        },
    }
    # A fork copies these with the record; this child is built from scratch.
    # placements / loadedMcp / activeAgent: the conversation's own skill and
    # MCP placements, the on-demand servers it has loaded, and its agent.
    # Without them a large parent's children fell back to project defaults.
    for pref in INHERITED_PREFERENCES:
        if parent.get(pref):
            child[pref] = copy.deepcopy(parent[pref])
    return _common(child, parent, item, files, now)


# ── the call ──────────────────────────────────────────────────────────────

def _clean_items(items: Any) -> List[Dict[str, Any]]:
    if not isinstance(items, list) or not items:
        raise ChatSpawnError("items must be a non-empty list.")
    if len(items) > MAX_ITEMS:
        raise ChatSpawnError(f"{len(items)} items; the limit is {MAX_ITEMS} per call.")
    out = []
    for n, it in enumerate(items, 1):
        if not isinstance(it, dict):
            raise ChatSpawnError(f"item {n} must be an object.")
        title = " ".join(str(it.get("title") or "").split())
        instruction = it.get("instruction")
        if not title:
            raise ChatSpawnError(f"item {n}: title must not be empty.")
        if len(title) > MAX_TITLE_CHARS:
            raise ChatSpawnError(f"item {n}: title is {len(title)} chars; max is {MAX_TITLE_CHARS}.")
        if not isinstance(instruction, str) or not instruction.strip():
            raise ChatSpawnError(f"item {n}: instruction must not be empty.")
        if len(instruction) > MAX_INSTRUCTION_CHARS:
            raise ChatSpawnError(f"item {n}: instruction is {len(instruction)} chars; "
                                 f"max is {MAX_INSTRUCTION_CHARS}.")
        context = it.get("context") or "auto"
        if context not in CONTEXT_MODES:
            raise ChatSpawnError(f"item {n}: context must be one of {', '.join(CONTEXT_MODES)}.")
        model = (it.get("model") or "").strip() or None
        priority = it.get("priority") or "normal"
        if priority not in PRIORITIES:
            raise ChatSpawnError(f"item {n}: priority must be one of {', '.join(PRIORITIES)}.")
        try:
            from app.utils.context_budget import clean_brief
            brief = clean_brief(it.get("files"))
        except ValueError as e:
            raise ChatSpawnError(f"item {n}: {e}") from None
        out.append({"title": title, "instruction": instruction.strip(),
                    "context": context, "model": model, "files": brief,
                    "priority": priority})
    return out


def _load(chat_id: str) -> Optional[Tuple[str, Dict[str, Any]]]:
    from app.mcp.tools.chat_history_tools import _load_chat
    from app.utils.paths import get_ziya_home
    return _load_chat(get_ziya_home(), chat_id)


def _inherit_retained(children: List[Dict[str, Any]]) -> None:
    """Copy into each child the retained tool results it starts with: a
    handoff child its parent's whole snapshot, a fork child the results its
    copied transcript names (app/utils/tool_result_store.py).

    Runs before the records are written, on the store's pool.  Each copy
    waits for the store's lock; inside _write_children's chat-record lock
    that wait held up every chat write in the project, and on a
    default-executor worker it held a thread every asyncio.to_thread shares.
    """
    from app.utils.tool_result_store import inherit, inherit_chat
    for child in children:
        try:
            if child.get("lineageKind") == "handoff":
                child["_retainedResultsInheritance"] = inherit(
                    child.get("branchedFrom"), child["id"], None, handoff=True, seal=True)
            else:
                inherit_chat(child)
        except Exception:  # noqa: BLE001 -- as the creation hook: never blocks a child
            child["_retainedResultsInheritance"] = {
                "status": "unavailable",
                "message": "Inherited retained tool results could not be copied."}


def _write_children(project_id: str, children: List[Dict[str, Any]]) -> None:
    """Write the children's records.  Their retained results were copied
    first (_inherit_retained), so the creation hook does not copy again."""
    from app.storage.chats import ChatStorage
    from app.utils.chat_message_ops import chat_record_lock
    from app.utils.paths import get_project_dir
    storage = ChatStorage(get_project_dir(project_id))
    with chat_record_lock(storage):
        for child in children:
            storage._write_json(storage._chat_file(child["id"]), child, results_inherited=True)
    # The tree's peer-file index exists from the first spawn, so what the
    # parent writes afterwards reaches its children (app/utils/peer_files.py).
    from app.utils import peer_files
    for root in {c.get("lineageRootId") for c in children}:
        peer_files.ensure_index(storage, root)
    try:
        from app.storage import chat_index
        for child in children:
            chat_index.on_chat_written(child["id"], project_id)
    except Exception as e:  # noqa: BLE001
        logger.debug(f"chat_spawn: index update failed: {e}")


async def _default_start_turn(conversation_id: str, trigger: Dict[str, Any]) -> str:
    from app.utils.server_turn import start_server_turn
    return await start_server_turn(conversation_id, trigger)


async def spawn_children(
    parent_id: Optional[str], items: Any, handoff_document: Optional[str] = None, *,
    start_turn: Callable[[str, Dict[str, Any]], Any] = _default_start_turn,
    measure: Callable[[Dict[str, Any], Optional[str]], Tuple[int, int]] = measure_parent,
    validate_model: Callable[[Optional[str]], Optional[str]] = _validate_model,
    active_ids: Optional[Callable[[], List[str]]] = None,
    report: bool = False,
    watch_join: bool = True,
) -> Dict[str, Any]:
    """Create one child conversation per item under ``parent_id`` and start
    a turn in each.  Raises ``ChatSpawnError`` (nothing created).

    Children beyond the lineage's running cap are created and queued, not
    refused: their result carries ``queued: true`` and their turn starts
    when a running one ends (``drain_queue``).

    ``report``: each child is told to post its findings back, and this
    conversation is resumed when all have finished (app/utils/spawn_join.py).
    """
    parent_id = (parent_id or "").strip()
    if not parent_id:
        raise ChatSpawnError("No current conversation to spawn from.")
    clean = _clean_items(items)

    def _prepare() -> Tuple[Any, ...]:
        loaded = _load(parent_id)
        if loaded is None:
            raise ChatSpawnError(
                "This conversation has not been saved yet; children are made from its record.")
        project_id, parent = loaded

        # Research context (design/research-modes.md).  A deep parent's
        # child recommends further avenues; it does not start children.
        from app.utils import spawn_join
        # The depth guard: an investigation allows a set number of levels of
        # children (the turn's ``levels``), counted down on each level.
        from app.utils.research_mode import CHILD_FIELD, spawn_plan
        own = parent.get(CHILD_FIELD) if isinstance(parent.get(CHILD_FIELD), dict) else {}
        left, context = spawn_plan(own, spawn_join.turn_mode(parent_id), report)
        if left is not None and left <= 0:
            what = (f"one avenue of a {own['parentRigor']} investigation"
                    if own.get("parentRigor") else "part of an investigation")
            raise ChatSpawnError(
                f"This conversation is {what}, and the levels of child conversations it "
                "allows are used. It cannot start children; list further avenues in your "
                "report and the conversation that started you decides.")
        exhaustive = bool(context) and context.get("parentRigor") == "exhaustive"
        max_depth = EXHAUSTIVE_MAX_DEPTH if exhaustive else MAX_DEPTH
        max_running = running_cap(exhaustive)

        depth = spawn_depth(parent, lambda cid: (_load(cid) or (None, None))[1])
        if depth >= max_depth:
            raise ChatSpawnError(
                f"This conversation is {depth} spawned levels deep; the limit is {max_depth}.")
        root = parent.get("lineageRootId") or parent["id"]
        for n, it in enumerate(clean, 1):
            err = validate_model(it["model"])
            if err:
                raise ChatSpawnError(f"item {n}: {err}")

        from app.utils.handoff_prelude import DRAFT_FIELD
        draft = parent.get(DRAFT_FIELD) if isinstance(parent.get(DRAFT_FIELD), dict) else {}
        document = (handoff_document or "").strip() or (draft.get("document") or "").strip()
        sizes: Dict[Optional[str], Tuple[int, int]] = {}
        kinds = []
        for it in clean:
            if it["context"] == "auto" and it["model"] not in sizes:
                sizes[it["model"]] = measure(parent, it["model"])
            kinds.append(choose_kind(it["context"], *sizes.get(it["model"], (0, 0))))
        if "handoff" in kinds and not document:
            raise ChatSpawnError(
                "This conversation is large enough that its children start from a handoff "
                "document instead of a copy of the transcript, and it has no handoff draft. "
                "Pass handoff_document: the background every child needs (objective, state, "
                "decisions, references). Each child's own task goes in its instruction.")

        # The parent's own selection (app/utils/conversation_selection.py).
        # Before one is stored: what the last window sent, which is lost on
        # a restart and differs by window.
        from app.utils.conversation_selection import get_selection
        stored = get_selection(parent)
        files = stored if stored is not None else turn_files(parent_id)
        now = int(time.time() * 1000)
        children = []
        if report:
            from app.utils.spawn_join import report_footer
            footer = report_footer(parent.get("title") or "", parent["id"])
            for it in clean:
                it["instruction"] += footer
        for it, kind in zip(clean, kinds):
            child = (build_handoff_child(parent, project_id, it, files, document, now)
                     if kind == "handoff" else build_fork_child(parent, project_id, it, files, now))
            # Set or cleared explicitly: a fork copy carries the parent's own.
            if context:
                child[CHILD_FIELD] = dict(context)
            else:
                child.pop(CHILD_FIELD, None)
            children.append(child)
        return project_id, children, root, max_running

    project_id, children, root, max_running = await asyncio.to_thread(_prepare)
    from app.utils.tool_result_store import run_on_store_pool
    await run_on_store_pool(_inherit_retained, children)

    # Start order when not every child fits: highest priority first, then
    # the order asked for (sorted is stable).
    rank = {c["id"]: _PRIORITY_RANK[it["priority"]] for c, it in zip(children, clean)}
    order = sorted(children, key=lambda c: rank[c["id"]])

    def _commit() -> List[Dict[str, Any]]:
        _write_children(project_id, children)
        # Admission.  A lineage that already has children waiting starts
        # none here, so the queue keeps its order; the drain below starts
        # the first by priority, then age, if a slot is free.
        with _admit_lock:
            for child in children:
                _spawned_parent[child["id"]] = parent_id
            while len(_spawned_parent) > _SPAWNED_ROOT_MAX:
                _spawned_parent.popitem(last=False)
            _root_cap[root] = max(_root_cap.get(root, 0), max_running)
            waiting = any(q["root"] == root for q in _queue.values())
            running = running_for_root(root, active_ids() if active_ids else None)
            free = 0 if waiting else max(0, _root_cap[root] - running)
            for child in order[:free]:
                _track(child["id"], root)
                _starting.add(child["id"])
        return order[:free]

    first = await asyncio.to_thread(_commit)
    now_ids = {c["id"] for c in first}
    later = [c for c in children if c["id"] not in now_ids]

    def _entry(child: Dict[str, Any]) -> Dict[str, Any]:
        from app.utils.ziya_links import chat_link
        out = {"conversationId": child["id"], "link": chat_link(child["id"]),
               "title": child["title"],
               "kind": "handoff" if child.get("lineageKind") == "handoff" else "fork"}
        if rank[child["id"]] != _PRIORITY_RANK["normal"]:
            out["priority"] = PRIORITIES[rank[child["id"]]]
        return out

    async def _start(child: Dict[str, Any]) -> Dict[str, Any]:
        out = _entry(child)
        try:
            started = start_turn(child["id"], {"kind": "spawn", "parentId": parent_id})
            if asyncio.iscoroutine(started):
                started = await started
            out["turnId"] = started
        except Exception as exc:  # noqa: BLE001 -- the child exists; report, do not raise
            logger.warning(f"⑂ CHAT_SPAWN: could not start a turn in {child['id'][:8]}: {exc!r}")
            out["turnError"] = str(exc)
        finally:
            _starting.discard(child["id"])
        return out

    begun = list(await asyncio.gather(*(_start(c) for c in first)))
    queued = [{**_entry(c), "queued": True} for c in later]
    # In the order asked for, whatever order they were started in.
    by_id = {s["conversationId"]: s for s in begun + queued}
    started = [by_id[c["id"]] for c in children]
    failed = [s for s in begun if s.get("turnError")]
    logger.info(f"⑂ CHAT_SPAWN: {parent_id[:8]} -> {len(started)} children "
                f"({sum(1 for s in started if s['kind'] == 'handoff')} handoff-style, "
                f"{len(failed)} not started, {len(queued)} queued)")
    message = (f"Started {len(begun) - len(failed)} conversation(s) under this one. "
               "Each is an ordinary conversation the user can open and continue; "
               "list their links in your reply.")
    if queued:
        message += (f" {len(queued)} more were created and are queued (queued: true): at most "
                    f"{_root_cap.get(root, 0)} spawned turns run at once under this "
                    "conversation's lineage, and each queued child starts by itself when a "
                    "running one ends, highest priority first and then in the order they "
                    "were asked for. Do not start them again or do their work yourself.")
    if report:
        from app.utils import spawn_join
        spawn_join.register(parent_id, list(started), watch=watch_join)
        message += (" Each child was told to post its findings into this conversation. "
                    "You are resumed here when all of them have finished, with a count of "
                    "who reported. A child that fails or goes quiet is restarted or reminded "
                    "for you, and one that still does not deliver is listed with the reason. "
                    "Finish what does not depend on them, say you are waiting for them, and "
                    "end this turn.")
    if failed:
        message += (f" {len(failed)} were created but their turn did not start "
                    "(see turnError); the user can open them and press send.")
    # Queued after the join knows them, so a drain never starts a child the
    # join has not heard of.
    for child in later:
        _queue[child["id"]] = {"root": root, "parent": parent_id, "start": start_turn,
                               "rank": rank[child["id"]]}
    if queued:
        await drain_queue(active_ids)
    return {"success": True, "projectId": project_id, "children": list(started), "message": message}
