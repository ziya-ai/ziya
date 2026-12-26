"""Priority hold: one conversation goes first and all other model work waits.

On a busy server (spawned trees, Task Card runs, delegates, turns in other
windows) every turn competes for the same provider quota, the same event
loop and the same worker threads.  ``claim(conversation_id)`` gives one
conversation priority.  While the hold is in force:

- Every other turn waits at its next model call.  The gate is at the top of
  the iteration loop in ``StreamingToolExecutor.stream_with_tools``, which
  chat turns, spawned children, Task Card tasks and delegates all run
  through.  A response that is already streaming and tool calls that are
  already running finish; nothing is cancelled and nothing is lost.
- Queued spawned children are not started (``chat_spawn.drain_queue``).
- The owner is exempt, and so is the work it starts: conversations it
  spawned, at any depth; Task Card runs launched from it (read from the
  run's usage attribution); anything registered with ``note_parent``.

Other conversations can join the hold with ``share(conversation_id)``: they
and their work pass the gate as the owner's do, and everything else keeps
waiting.  ``leave(conversation_id)`` takes one out again without releasing
the rest.

The hold ends on ``release()``, when another conversation claims it, or by
itself once the conversations that have it and their work have been idle for
``IDLE_RELEASE_SECONDS``, so a hold that was forgotten cannot stall the
server for good.

State is in memory: a restart releases the hold.  Other processes
(``ziya task`` run from a shell, a second server) are not reached.  This is
not ``spawn_supervisor.pause_children``, which cancels the running turns of
one supervised tree and holds them until resumed.
"""
from __future__ import annotations

import asyncio
import threading
import time
from collections import OrderedDict
from typing import Any, AsyncIterator, Callable, Dict, List, Optional, Sequence, Tuple

from app.utils.logging_utils import logger

# The relay hold reason of a turn waiting at the gate.  A held turn is not
# cancelled for having no viewer and is not counted as stalled by the spawn
# supervisor (chat_turn_relay.idle_info).
HOLD_REASON = "priority"
# The processing state the browser shows for a turn waiting at the gate.
PROCESSING_STATE = "held_for_priority"
POLL_SECONDS = 1.0
HEARTBEAT_SECONDS = 15.0
# The hold lapses when the owner and its work have done nothing for this long.
IDLE_RELEASE_SECONDS = 15 * 60.0
# A rate limit does not end a turn of the conversation that has priority:
# the model loop retries it this often, for this long, then gives up as any
# turn does (StreamingToolExecutor._classify_and_handle_error).
THROTTLE_RETRY_DELAY = 3.0
THROTTLE_RETRY_SECONDS = 180.0
# How often the idle check asks the relay whether the owner is working.
_WORKING_CHECK_SECONDS = 5.0
_PARENTS_MAX = 20_000
_WAITED_MAX = 4_096
_LINEAGE_DEPTH = 64

_FROM_CONTEXT: Any = object()

_lock = threading.RLock()
_owner: Optional[str] = None
# Conversations that share the hold with ``_owner`` (``share``).  They and
# their work pass the gate as the owner's do.
_sharers: List[str] = []
_label = ""
_since = 0.0        # epoch seconds, for display
_seen = 0.0         # monotonic: the owner or its work was last seen working
_checked = 0.0      # monotonic: the relay was last asked
# child id -> the conversation that started it (delegates; chat_spawn and
# Task Card runs are found without registering).
_parents: "OrderedDict[str, str]" = OrderedDict()
# gate key -> monotonic start of the wait in progress / its conversation.
_waiting: Dict[str, float] = {}
_waiting_ids: Dict[str, str] = {}
# gate key -> seconds spent in finished waits.
_waited: "OrderedDict[str, float]" = OrderedDict()


def _mono() -> float:
    return time.monotonic()


def note_parent(child_id: Optional[str], parent_id: Optional[str]) -> None:
    """``child_id`` is work ``parent_id`` started: it is not held while
    ``parent_id`` (or an ancestor of it) has priority."""
    if not child_id or not parent_id or child_id == parent_id:
        return
    with _lock:
        _parents.pop(child_id, None)
        _parents[child_id] = parent_id
        while len(_parents) > _PARENTS_MAX:
            _parents.popitem(last=False)


def is_active() -> bool:
    """Whether a hold is in force (after the idle check)."""
    return _current() is not None


def is_child(conversation_id: Optional[str]) -> bool:
    """Whether ``conversation_id`` was registered as work another
    conversation started (``note_parent``: delegates)."""
    return bool(conversation_id) and conversation_id in _parents


def _launcher() -> Optional[str]:
    """The conversation a Task Card run in this context was launched from."""
    try:
        from app.context import get_usage_attribution
        return (get_usage_attribution() or {}).get("conversation_id") or None
    except Exception as exc:  # noqa: BLE001 -- unknown: not exempt
        logger.debug(f"⏸ PRIORITY: launcher lookup failed: {exc!r}")
        return None


def _spawn_parent(conversation_id: str) -> Optional[str]:
    """The conversation whose chat_spawn created this one, from what this
    process holds in memory.  Never reads a record: the gate runs on the
    event loop."""
    try:
        from app.utils import chat_spawn
        parent = chat_spawn._spawned_parent.get(conversation_id)
        if parent:
            return parent
        from app.utils import spawn_join
        for parent_id, join in list(spawn_join._joins.items()):
            if conversation_id in join.children:
                return parent_id
    except Exception as exc:  # noqa: BLE001 -- unknown: not exempt
        logger.debug(f"⏸ PRIORITY: lineage lookup failed: {exc!r}")
    return None


def _belongs(conversation_id: Optional[str], owner: str, launcher: Optional[str]) -> bool:
    """Whether ``conversation_id`` is ``owner`` or work it started."""
    for start in (conversation_id, launcher):
        cur, seen = start, set()
        while cur and cur not in seen and len(seen) < _LINEAGE_DEPTH:
            if cur == owner:
                return True
            seen.add(cur)
            cur = _parents.get(cur) or _spawn_parent(cur)
    return False


def _active_ids() -> List[str]:
    from app.agents import chat_turn_relay
    return chat_turn_relay.active_conversation_ids()


def _belongs_any(conversation_id: Optional[str], owners: Sequence[str],
                 launcher: Optional[str]) -> bool:
    """Whether ``conversation_id`` is one of ``owners`` or work one started."""
    return any(_belongs(conversation_id, owner, launcher) for owner in owners)


def _queued_ids() -> List[str]:
    """Spawned children waiting for a slot, those held by a pause left out:
    a paused child is not pending work."""
    from app.utils import chat_spawn
    return [cid for cid in list(chat_spawn._queue) if cid not in chat_spawn._held]


def _owner_working(owners: Sequence[str]) -> bool:
    """Whether a conversation that has priority, or one it spawned, has a
    turn running or a child waiting to start."""
    try:
        return any(_belongs_any(cid, owners, None)
                   for cid in (*_active_ids(), *_queued_ids()))
    except Exception as exc:  # noqa: BLE001 -- cannot tell: the idle clock runs
        logger.debug(f"⏸ PRIORITY: relay lookup failed: {exc!r}")
        return False


def _holders() -> Tuple[str, ...]:
    """The conversations that have priority, after the idle check: the
    owner first, then those sharing with it.  Empty when no hold is in force."""
    global _seen, _checked
    if _owner is None:
        return ()
    with _lock:
        if _owner is None:
            return ()
        owners = (_owner, *_sharers)
        now = _mono()
        if now - _checked >= _WORKING_CHECK_SECONDS:
            _checked = now
            if _owner_working(owners):
                _seen = now
        if now - _seen < IDLE_RELEASE_SECONDS:
            return owners
    release(reason=f"idle for {IDLE_RELEASE_SECONDS:.0f}s")
    return ()


def _current() -> Optional[str]:
    """The conversation that took the hold, after the idle check."""
    owners = _holders()
    return owners[0] if owners else None


def claim(conversation_id: str, label: str = "") -> Dict[str, Any]:
    """Give ``conversation_id`` priority.  Replaces any earlier hold."""
    global _owner, _label, _since, _seen, _checked
    if not conversation_id:
        raise ValueError("a conversation id is required")
    with _lock:
        previous = _owner
        _sharers.clear()
        _owner, _label, _since = conversation_id, (label or "").strip(), time.time()
        _seen = _checked = _mono()
    if previous != conversation_id:
        logger.info(f"⏸ PRIORITY: {conversation_id[:8]} has priority; other turns wait at "
                    "their next model call"
                    + (f" (was {previous[:8]})" if previous else ""))
    return status(conversation_id)


def share(conversation_id: str, label: str = "") -> Dict[str, Any]:
    """Add ``conversation_id`` to the conversations that have priority.
    The hold stays in force: everything outside them and their work keeps
    waiting.  With no hold in force this is ``claim``."""
    global _seen
    if not conversation_id:
        raise ValueError("a conversation id is required")
    added = False
    with _lock:
        held = _owner is not None
        if held and conversation_id != _owner and conversation_id not in _sharers:
            _sharers.append(conversation_id)
            _seen = _mono()
            added = True
    if not held:
        return claim(conversation_id, label)
    if added:
        logger.info(f"⏸ PRIORITY: {conversation_id[:8]} shares priority; other turns keep waiting")
    return status(conversation_id)


def leave(conversation_id: str) -> Dict[str, Any]:
    """Take ``conversation_id`` out of the conversations that have priority.
    The hold stays for the others, and this one waits at its next model
    call.  When the conversation that took the hold leaves, the one that
    has shared longest takes its place; when the last one leaves, the hold
    is released."""
    global _owner, _label
    last = left = False
    with _lock:
        if conversation_id in _sharers:
            _sharers.remove(conversation_id)
            left = True
        elif conversation_id and _owner == conversation_id:
            if _sharers:
                _owner, _label = _sharers.pop(0), ""
                left = True
            else:
                last = True
    if last:
        release(reason="the last conversation with priority left")
    elif left:
        logger.info(f"⏸ PRIORITY: {conversation_id[:8]} no longer shares priority")
    return status(conversation_id)


def set_label(conversation_id: str, label: str) -> bool:
    """Name the hold of ``conversation_id`` for the notice other
    conversations show.  Ignored when that conversation no longer has it."""
    global _label
    with _lock:
        if not conversation_id or _owner != conversation_id:
            return False
        _label = (label or "").strip()
    return True


def _fill_label(conversation_id: str) -> None:
    set_label(conversation_id, title_of(conversation_id))


def label_later(conversation_id: str) -> None:
    """Read the owner's title and name the hold with it, on a thread of its
    own.  The claim does not wait for it: on the busy server the hold is
    for, every worker of the loop's default executor can be occupied, and a
    claim queued behind them is a button that does nothing."""
    threading.Thread(target=_fill_label, args=(conversation_id,),
                     name="ziya-priority-label", daemon=True).start()


def release(reason: str = "released") -> Dict[str, Any]:
    """End the hold, whichever conversation has it.  Waiting turns carry on
    within ``POLL_SECONDS`` and the spawn queue is drained."""
    global _owner, _label
    with _lock:
        previous, _owner, _label = _owner, None, ""
        _sharers.clear()
    if previous:
        logger.info(f"⏸ PRIORITY: hold of {previous[:8]} ended ({reason})")
        try:
            from app.utils import chat_spawn
            chat_spawn.request_drain()
        except Exception as exc:  # noqa: BLE001 -- the sweep drains it later
            logger.debug(f"⏸ PRIORITY: drain request failed: {exc!r}")
    return status()


def should_wait(conversation_id: Optional[str], *, launcher: Any = _FROM_CONTEXT) -> bool:
    """Whether a turn in ``conversation_id`` waits before its next model
    call.  ``launcher`` is the conversation that launched it when it is a
    Task Card run; by default it is read from the caller's usage
    attribution.  Pass ``None`` to judge by lineage alone."""
    global _seen
    if not conversation_id:
        return False
    owners = _holders()
    if not owners:
        return False
    if launcher is _FROM_CONTEXT:
        launcher = _launcher()
    if _belongs_any(conversation_id, owners, launcher):
        _seen = _mono()                    # the owner's work is at a model call
        return False
    return True


def has_priority(conversation_id: Optional[str] = None) -> bool:
    """Whether ``conversation_id`` is the conversation that has priority, or
    work it started.  By default the conversation of the calling turn
    (``app.context``), so code deep in a turn can ask without being handed
    the id.  False when no hold is in force."""
    if conversation_id is None:
        try:
            from app.context import get_conversation_id_or_none
            conversation_id = get_conversation_id_or_none()
        except Exception as exc:  # noqa: BLE001 -- unknown: no priority
            logger.debug(f"⏸ PRIORITY: conversation lookup failed: {exc!r}")
            return False
    if not conversation_id:
        return False
    owners = _holders()
    return bool(owners) and _belongs_any(conversation_id, owners, _launcher())


async def wait(conversation_id: Optional[str], *, key: Optional[str] = None,
               cancelled: Optional[Callable[[], bool]] = None
               ) -> AsyncIterator[Dict[str, Any]]:
    """Hold a turn at the gate until it may go on.

    Yields the chunks to forward: the ``held_for_priority`` processing
    state when the wait starts, a heartbeat every ``HEARTBEAT_SECONDS``,
    and ``awaiting_model_response`` when it ends.  Ends on release, when
    this conversation becomes the owner's work, or when ``cancelled()`` is
    true.  A cancelled task leaves through ``asyncio.sleep``.  ``key``
    names the waiter for ``waited_seconds``: tasks of one run share a
    conversation id, so the executor passes each one's feedback key.
    """
    if not conversation_id:
        return
    launcher = _launcher()
    if not should_wait(conversation_id, launcher=launcher):
        return
    key = key or conversation_id
    started = _mono()
    with _lock:
        _waiting[key], _waiting_ids[key] = started, conversation_id
    logger.info(f"⏸ PRIORITY: {conversation_id[:8]} waits before its next model call")
    from app.agents import chat_turn_relay
    try:
        async with chat_turn_relay.held(conversation_id, HOLD_REASON):
            yield {'type': 'processing_state', 'state': PROCESSING_STATE}
            beat = started
            while should_wait(conversation_id, launcher=launcher):
                if cancelled is not None and cancelled():
                    break
                await asyncio.sleep(POLL_SECONDS)
                if _mono() - beat >= HEARTBEAT_SECONDS:
                    beat = _mono()
                    yield {'type': 'heartbeat', 'heartbeat': True}
    finally:
        with _lock:
            begun = _waiting.pop(key, None)
            _waiting_ids.pop(key, None)
            if begun is not None:
                _waited[key] = _waited.pop(key, 0.0) + (_mono() - begun)
                while len(_waited) > _WAITED_MAX:
                    _waited.popitem(last=False)
        logger.info(f"⏸ PRIORITY: {conversation_id[:8]} waited {_mono() - started:.0f}s")
    yield {'type': 'processing_state', 'state': 'awaiting_model_response'}


def waited_seconds(key: Optional[str]) -> float:
    """Seconds the waiter ``key`` has spent at the gate, the wait in
    progress included.  A Task block's time budget does not run while it
    waits (app/agents/task_executor.py)."""
    if not key:
        return 0.0
    with _lock:
        total = _waited.get(key, 0.0)
        begun = _waiting.get(key)
    return total + (_mono() - begun if begun is not None else 0.0)


def is_waiting(key: Optional[str]) -> bool:
    return bool(key) and key in _waiting


def waiting_ids() -> set:
    """The conversations with a turn waiting at the gate now."""
    with _lock:
        return set(_waiting_ids.values())


def other_work(conversation_id: Optional[str]) -> int:
    """How much a hold by ``conversation_id`` would stop: running turns
    that are not its own, live Task Card runs and queued children."""
    count = 0
    try:
        count += sum(1 for cid in _active_ids()
                     if cid != conversation_id
                     and not (conversation_id and _belongs(cid, conversation_id, None)))
    except Exception as exc:  # noqa: BLE001 -- a count, not a decision
        logger.debug(f"⏸ PRIORITY: turn count failed: {exc!r}")
    try:
        from app.agents import live_runs
        count += len(live_runs.live_run_ids())
    except Exception as exc:  # noqa: BLE001
        logger.debug(f"⏸ PRIORITY: run count failed: {exc!r}")
    try:
        from app.utils import chat_spawn
        count += chat_spawn.queued_count()
    except Exception as exc:  # noqa: BLE001
        logger.debug(f"⏸ PRIORITY: queue count failed: {exc!r}")
    return count


def _gate_bound_ids() -> List[str]:
    """Running turns that will reach the gate: every running turn except
    one parked waiting for its diffs to be applied, which makes no model
    call until a person acts."""
    from app.agents import chat_turn_relay
    return chat_turn_relay.restart_blocking_conversation_ids()


def still_running() -> int:
    """How much other work has not reached the gate yet: turns and Task
    Card runs that are finishing the response or tool call they had in
    flight when the hold was taken.  0 when no hold is in force.  With
    ``status()['waiting']`` this says how far the hold has taken effect."""
    owners = _holders()
    if not owners:
        return 0
    waiting = waiting_ids()
    count = 0
    try:
        count += sum(1 for cid in _gate_bound_ids()
                     if cid not in waiting and not _belongs_any(cid, owners, None))
    except Exception as exc:  # noqa: BLE001 -- a count, not a decision
        logger.debug(f"⏸ PRIORITY: running turn count failed: {exc!r}")
    try:
        from app.agents import live_runs
        for run_id in live_runs.live_run_ids():
            if run_id in waiting:
                continue
            launcher = live_runs.run_meta(run_id).get("conversation_id")
            if not _belongs_any(None, owners, launcher):
                count += 1
    except Exception as exc:  # noqa: BLE001
        logger.debug(f"⏸ PRIORITY: running run count failed: {exc!r}")
    return count


def status(conversation_id: Optional[str] = None) -> Dict[str, Any]:
    """The hold as the composer shows it.  With ``conversation_id``: whether
    that conversation has it (``mine``), would wait (``held``), and how
    much other work there is (``others``)."""
    owners = _holders()
    owner = owners[0] if owners else None
    with _lock:
        label, since = _label, _since
        waiting = sorted(set(_waiting_ids.values()))
    out: Dict[str, Any] = {
        "active": owner is not None, "owner": owner, "owners": list(owners),
        "label": label if owner else "", "since": since if owner else None,
        "waiting": waiting if owner else [],
        # Other work still finishing what it had in flight (still_running).
        "running": still_running() if owner else 0,
        "idleReleaseSeconds": IDLE_RELEASE_SECONDS,
    }
    if conversation_id:
        out["conversation"] = conversation_id
        out["mine"] = conversation_id in owners
        out["held"] = bool(owners) and not _belongs_any(conversation_id, owners, None)
        out["others"] = other_work(conversation_id)
    return out


def title_of(conversation_id: str) -> str:
    """The conversation's title, for the notice other conversations show.
    Reads the record: run it off the event loop."""
    try:
        from app.utils import chat_post
        loaded = chat_post._load(conversation_id)
        return str((loaded[1] if loaded else {}).get("title") or "")
    except Exception as exc:  # noqa: BLE001 -- the notice says "another conversation"
        logger.debug(f"⏸ PRIORITY: title read failed for {conversation_id[:8]}: {exc!r}")
        return ""


def _reset_for_tests() -> None:
    global _owner, _label, _since, _seen, _checked
    with _lock:
        _owner, _label, _since, _seen, _checked = None, "", 0.0, 0.0, 0.0
        _sharers.clear()
        _parents.clear()
        _waiting.clear()
        _waiting_ids.clear()
        _waited.clear()
