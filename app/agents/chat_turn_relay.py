"""
Chat Turn Relay — makes a chat turn a server-owned task that HTTP responses
*subscribe to*, instead of a coroutine the response *owns*.

Today a chat turn lives exactly as long as the ``/api/chat`` response: when
the tab reloads, the socket drops, Starlette cancels the response task, and
the turn — including any tool call or human-consent wait inside it — dies
with it.  Under this relay the turn runs in its own task, every SSE frame it
produces is recorded in a bounded per-conversation buffer and fanned out to
whoever is currently subscribed, and a client that connects late (reload,
second window, CLI ``/join``) gets a replay of what it missed followed by the
live tail.  See design/consent-runtime.md §Chat turn relay.

Frames, not events.  ``stream_chunks`` already yields fully formatted SSE
frames (``"data: {...}\\n\\n"``), so the relay is content-agnostic: it never
has to know the event vocabulary, and the reattach endpoint can serve the
same bytes the original response would have.  The one place it looks inside
a frame is the on-the-fly fold of adjacent ``{"content": ...}`` frames,
which keeps a 50k-token answer from costing 50k buffer slots (mirrors the
``task_text_delta`` fold in task_run_stream_relay).  Because frames are
immutable strings the fold REPLACES the last entry rather than mutating it,
so the shared-dict replay hazard that relay documents cannot occur here.

Durability.  The in-memory buffer lives for the turn plus 5 minutes, and
nothing else holds the assistant's answer (the frontend persists it only
from a live stream).  Each turn is therefore also checkpointed to disk
(app/agents/chat_turn_store.py) at most every few seconds while it runs and
once when it ends.  The read API (status, all_statuses, has_turn,
headers_for, subscribe) falls back to that record when the turn is no
longer in memory, so a turn that finished with nobody watching, or that a
server restart interrupted, can still be replayed by a reattaching tab.

Disconnect semantics (design decision, not incidental):
  * A subscriber leaving does NOT cancel the turn.  If it did, reconnection
    would be meaningless.
  * When the LAST subscriber leaves a running turn, a grace timer starts;
    on expiry the turn is cancelled, so a turn with no viewer cannot burn
    tokens indefinitely.  A new subscriber cancels the timer.
  * Once a turn has run a tool it is agentic work that may legitimately run
    unwatched (a job_wait, a headless batch); it then uses
    ZIYA_CHAT_TURN_UNWATCHED_GRACE_SECS instead, where 0 (the default)
    means it is never cancelled for lack of a viewer.  The iteration and
    per-turn tool ceilings still bound it.
  * While the turn is HELD (``hold()`` — a pending human decision, or a
    tool call in progress), the grace timer is suspended.
  * Explicit ``cancel_turn`` (the Stop button, via ``/api/abort-stream``)
    cancels immediately regardless.

Modeled on app/agents/task_run_stream_relay.py (WebSocket, dict events) and
app/agents/delegate_stream_relay.py; this is the third instance of the same
pattern, applied to the SSE chat path.
"""

import asyncio
import json
import os
import threading
import time
import uuid
from collections import deque
from concurrent.futures import ThreadPoolExecutor
from contextlib import asynccontextmanager
from typing import Any, AsyncGenerator, AsyncIterator, Deque, Dict, List, Optional, Set, Tuple

from app.agents import chat_turn_store as _store
from app.config.env_registry import ziya_env
from app.utils.logging_utils import logger

# Bounds on the per-turn replay buffer.  Content frames are folded, so the
# slot cap mostly bounds tool/lifecycle events; the byte cap bounds the
# folded text.  When either is exceeded the OLDEST frames are dropped and
# counted, and a late subscriber is told its replay is incomplete rather
# than being handed a stream that silently starts mid-answer.
_MAX_FRAMES = 20_000
_MAX_BYTES = 16 * 1024 * 1024

# How long a FINISHED turn's buffer is retained IN MEMORY for late
# reattach.  After that the disk record answers.
_FINISHED_RETENTION_SECONDS = 300.0

# At most one disk checkpoint per turn per this many seconds while it runs.
_CHECKPOINT_INTERVAL_SECONDS = 5.0

# Hold reasons with this prefix mark a tool call (tool_execution).
TOOL_HOLD_PREFIX = "tool:"

# Identifies this server process in disk records: a record still marked
# active but written by another boot was interrupted by a restart.
_BOOT_ID = uuid.uuid4().hex

# Sentinel pushed onto subscriber queues when the turn ends.
_END = None

# A frame prefix that identifies a plain content delta.  json.dumps of a
# single-key dict {'content': x} is byte-stable, so a prefix test is exact.
_CONTENT_PREFIX = 'data: {"content": '

# What a plain content frame ends with: the closing quote of the text, the
# closing brace, and the SSE terminator.
_CONTENT_SUFFIX = '"}\n\n'

# The keepalive frame app/server.py emits (always this exact serialization).
# A turn parked in a diff-apply hold emits one every 15 s, for days.
_HEARTBEAT_FRAME = 'data: {"heartbeat": true, "type": "heartbeat"}\n\n'

# Present in every ``diff_wait`` frame; a cheap pre-test before parsing.
_APPLY_WAIT_MARK = '"diff_wait"'

# Keys of the public status shape (what the frontend's ChatTurnStatus reads).
_STATUS_KEYS = (
    "conversation_id", "turn_id", "active", "held", "hold_reasons", "cancelled",
    "error", "started_at", "finished_at", "subscribers", "buffered_frames",
    "dropped_frames", "ran_tool", "end_reason", "server_authored",
)

# Checkpoint writes run on their own small pool, not the default executor
# every asyncio.to_thread shares.  Stall report of 2026-12-07: 20 of the
# default executor's 22 workers were writing checkpoints, so no other
# offloaded work could start for 5 s.  Two workers bound how many threads
# encode frames at once; a queued save of an older snapshot returns at once
# (_save_sync's sequence check).
_CHECKPOINT_POOL = ThreadPoolExecutor(max_workers=2, thread_name_prefix="ziya-turn-ckpt")


def _sse(payload: Dict[str, Any]) -> str:
    return f"data: {json.dumps(payload)}\n\n"


def _grace_seconds() -> float:
    try:
        return float(ziya_env("ZIYA_CHAT_TURN_DISCONNECT_GRACE_SECS"))
    except Exception:  # noqa: BLE001 — registry absent in some test contexts
        return 60.0


def _unwatched_grace_seconds() -> Optional[float]:
    """Grace for a turn that has run a tool; None = never cancel."""
    try:
        v = float(ziya_env("ZIYA_CHAT_TURN_UNWATCHED_GRACE_SECS"))
    except Exception:  # noqa: BLE001 — unregistered: default is "never"
        v = 0.0
    return v if v > 0 else None


class _Turn:
    __slots__ = (
        "conversation_id", "turn_id", "task", "frames", "frame_bytes",
        "dropped", "subscribers", "done", "cancelled", "error", "started_at",
        "finished_at", "headers", "holds", "grace_task", "retention_task",
        "ran_tool", "end_reason", "checkpoint_task", "snap_seq", "saved_seq",
        "save_mutex", "server_authored", "last_frame_at", "awaiting_apply",
        "apply_wait_at", "tail_is_content", "frames_rev", "saved_frames_rev",
    )

    def __init__(self, conversation_id: str, headers: Optional[Dict[str, str]],
                 server_authored: bool = False):
        self.conversation_id = conversation_id
        # The server saves this turn's answer to the chat record itself
        # (app/utils/server_turn.py).  Such a turn needs no viewer, and a
        # browser must not reattach and save a second copy.
        self.server_authored = bool(server_authored)
        self.turn_id = uuid.uuid4().hex
        self.task: Optional[asyncio.Task] = None
        self.frames: Deque[str] = deque()
        # The last buffered frame is a plain {"content": <str>} frame, so
        # the next content delta can be folded into it (see _record).
        self.tail_is_content = False
        self.frame_bytes = 0
        self.dropped = 0
        self.subscribers: Set[asyncio.Queue] = set()
        self.done = False
        self.cancelled = False
        self.error: Optional[str] = None
        self.started_at = time.time()
        # When the source last produced a frame (spawn_supervisor's hung check).
        self.last_frame_at = self.started_at
        # Parked in a diff-apply hold: the response is written and the turn
        # only waits for Apply clicks (see _note_apply_wait).  apply_wait_at
        # is when that hold last started, had a diff applied, or ended.
        self.awaiting_apply = False
        self.apply_wait_at: Optional[float] = None
        self.finished_at: Optional[float] = None
        self.headers: Dict[str, str] = dict(headers or {})
        self.holds: Set[str] = set()
        self.grace_task: Optional[asyncio.Task] = None
        self.retention_task: Optional[asyncio.Task] = None
        self.ran_tool = False
        self.end_reason: Optional[str] = None
        self.checkpoint_task: Optional[asyncio.Task] = None
        self.snap_seq = 0
        self.saved_seq = 0
        self.save_mutex = threading.Lock()
        # Bumped whenever the frame buffer changes (_record).  A checkpoint
        # whose buffer is the one already on disk rewrites only the status:
        # a turn parked in job_wait rewrote megabytes of unchanged frames
        # every 5 s (stall report of 2026-12-07).
        self.frames_rev = 0
        self.saved_frames_rev = -1

    def status(self) -> Dict[str, Any]:
        return {
            "conversation_id": self.conversation_id,
            "turn_id": self.turn_id,
            "active": not self.done,
            "held": bool(self.holds),
            "hold_reasons": sorted(self.holds),
            "cancelled": self.cancelled,
            "error": self.error,
            "started_at": self.started_at,
            "finished_at": self.finished_at,
            "subscribers": len(self.subscribers),
            "buffered_frames": len(self.frames),
            "dropped_frames": self.dropped,
            "ran_tool": self.ran_tool,
            "end_reason": self.end_reason,
            "server_authored": self.server_authored,
            # Parked in a diff-apply hold: the browser's running-turn poll
            # shows it as waiting on the user (frontend serverWaitStore).
            "awaiting_apply": self.awaiting_apply,
        }


# conversation_id → the current (running or recently finished) turn.
_turns: Dict[str, _Turn] = {}
_lock = asyncio.Lock()


# ── recording ─────────────────────────────────────────────────────────────

def _plain_content(frame: str) -> bool:
    """True when ``frame`` is exactly ``{"content": <str>}``.  Parses the
    frame given, which is one delta; never the accumulated text."""
    if not (frame.startswith(_CONTENT_PREFIX) and frame.endswith(_CONTENT_SUFFIX)):
        return False
    try:
        cur = json.loads(frame[6:])
    except ValueError:
        return False
    return isinstance(cur, dict) and set(cur) == {"content"} and isinstance(cur["content"], str)


def _record(turn: _Turn, frame: str) -> bool:
    """Append a frame, folding into the previous one when both are plain
    content deltas.  Caller holds ``_lock``.  Returns whether the buffer
    changed (a repeated keepalive does not change it).

    The fold joins the two serialized frames: the previous frame without its
    closing ``"}`` and terminator, then the new frame's text from after its
    opening quote.  Each JSON string body is valid by itself, so the join is
    the serialization of the concatenated text.  The fold used to parse and
    re-serialize the whole accumulated frame for every delta, which cost
    457 ms of event-loop time over one 61,500-character answer.

    Consecutive keepalive frames are kept as one.  A turn parked waiting for
    Apply emits nothing else, and after 82 hours its heartbeats had pushed
    the answer and the ``diff_wait`` frame out of the replay buffer, so a
    reload replayed heartbeats only.
    """
    buf = turn.frames
    if frame == _HEARTBEAT_FRAME:
        if buf and buf[-1] == _HEARTBEAT_FRAME:
            return False
        turn.tail_is_content = False
    elif _plain_content(frame):
        if turn.tail_is_content and buf:
            folded = buf[-1][:-len(_CONTENT_SUFFIX)] + frame[len(_CONTENT_PREFIX) + 1:]
            turn.frame_bytes += len(folded) - len(buf[-1])
            buf[-1] = folded
            _trim(turn)
            turn.frames_rev += 1
            return True
        turn.tail_is_content = True
    else:
        turn.tail_is_content = False
    buf.append(frame)
    turn.frame_bytes += len(frame)
    _trim(turn)
    turn.frames_rev += 1
    return True


def _trim(turn: _Turn) -> None:
    buf = turn.frames
    while buf and (len(buf) > _MAX_FRAMES or turn.frame_bytes > _MAX_BYTES):
        # Never drop the only frame: a single oversized frame must still be
        # replayable or the byte cap would empty the buffer entirely.
        if len(buf) == 1:
            break
        gone = buf.popleft()
        turn.frame_bytes -= len(gone)
        turn.dropped += 1


# How every error frame app/server.py writes begins (json.dumps keeps the
# key order, and 'error' is the first key of each).
_ERROR_PREFIX = 'data: {"error": '
# Frames that mean the turn went on after an error: text or a tool call.
_PROGRESS_PREFIXES = (_CONTENT_PREFIX, 'data: {"tool_start": ', 'data: {"tool_result": ')


def _note_error(turn: _Turn, frame: str) -> None:
    """Track whether the turn's last word was an error the server reported.

    The source reports a known failure (expired credentials, a refused
    request) as an error frame and then returns normally, so the pump saw a
    clean end and the turn was recorded as ``completed`` with no error
    (conversation 665627e5, 2026-12-07).  The error is kept until the turn
    produces text or a tool call again: a turn resumed after a recovery
    choice did not end on its error.  Caller holds ``_lock``."""
    if frame.startswith(_PROGRESS_PREFIXES):
        turn.error = None
        return
    if not frame.startswith(_ERROR_PREFIX):
        return
    try:
        ev = json.loads(frame[6:])
    except ValueError:
        return
    if not isinstance(ev, dict) or ev.get("error_type") == "tool_error":
        return
    text = ev.get("error")
    if isinstance(text, str) and text:
        turn.error = text[:500]


def _note_apply_wait(turn: _Turn, frame: str) -> None:
    """Track whether the turn is parked in a diff-apply hold.

    The executor announces the hold with ``diff_wait`` frames
    (design/await-diff-apply.md): ``waiting`` when it starts and again after
    each apply, ``done`` when it ends and the model goes on.  A turn in that
    wait has finished its response and can sit there for days, so it is not
    work a restart would stop (``restart_blocking_conversation_ids``).
    Caller holds ``_lock``."""
    if _APPLY_WAIT_MARK not in frame:
        return
    try:
        ev = json.loads(frame[6:])
    except ValueError:
        return
    if not isinstance(ev, dict) or ev.get("type") != "diff_wait":
        return
    turn.awaiting_apply = ev.get("state") == "waiting"
    turn.apply_wait_at = time.time()


async def _publish(turn: _Turn, frame: str) -> None:
    """Record and fan out under ONE lock hold so replay and live tail
    partition the frame sequence exactly (nothing twice, nothing lost)."""
    async with _lock:
        changed = _record(turn, frame)
        _note_apply_wait(turn, frame)
        _note_error(turn, frame)
        turn.last_frame_at = time.time()
        queues = list(turn.subscribers)
        # Nothing to save for a keepalive the buffer already ends with.
        if changed:
            _schedule_checkpoint(turn)
    for q in queues:
        q.put_nowait(frame)


async def _finish(turn: _Turn) -> None:
    async with _lock:
        turn.done = True
        turn.finished_at = time.time()
        queues = list(turn.subscribers)
        if turn.grace_task and not turn.grace_task.done():
            turn.grace_task.cancel()
        turn.grace_task = None
        if turn.checkpoint_task and not turn.checkpoint_task.done():
            turn.checkpoint_task.cancel()
        turn.checkpoint_task = None
        turn.retention_task = asyncio.create_task(
            _drop_after(turn, _FINISHED_RETENTION_SECONDS))
    for q in queues:
        q.put_nowait(_END)
    await _checkpoint_now(turn)
    # A turn of a supervised spawn tree ending is what moves the tree on
    # (app/utils/spawn_supervisor.py).  After the checkpoint, so the record
    # the supervisor reads is the finished one.  Never raises.
    from app.utils import spawn_supervisor
    spawn_supervisor.note_turn_end(turn.conversation_id)


async def _drop_after(turn: _Turn, delay: float) -> None:
    try:
        await asyncio.sleep(delay)
    except asyncio.CancelledError:
        return
    async with _lock:
        if _turns.get(turn.conversation_id) is turn:
            del _turns[turn.conversation_id]
    logger.debug(f"📡 CHAT_TURN_RELAY: dropped finished turn for {turn.conversation_id[:8]}")


# ── disk checkpoints ──────────────────────────────────────────────────────

def _schedule_checkpoint(turn: _Turn, delay: float = None) -> None:
    """Arrange a checkpoint unless one is already pending.  Caller holds
    ``_lock``.  The snapshot is taken when the write runs, so frames that
    arrive while it is pending are included."""
    if turn.done:
        return
    t = turn.checkpoint_task
    if t is not None and not t.done():
        if delay is None:
            return
        # An immediate request (tool start) must not wait out a pending
        # interval checkpoint.  Cancelling one already mid-write is safe:
        # the thread finishes, and _save_sync's sequence check keeps the
        # newer snapshot authoritative.
        t.cancel()
    d = _CHECKPOINT_INTERVAL_SECONDS if delay is None else delay
    turn.checkpoint_task = asyncio.create_task(_checkpoint_after(turn, d))


async def _checkpoint_after(turn: _Turn, delay: float) -> None:
    try:
        await asyncio.sleep(delay)
    except asyncio.CancelledError:
        return
    await _checkpoint_now(turn)


def _save_sync(turn: _Turn, seq: int, status: Dict[str, Any], frames: Optional[List[str]],
               dropped: int, frames_rev: Optional[int] = None) -> None:
    # Monotonic: a slower write of an older snapshot never lands after a
    # newer one (the final save at finish races a checkpoint in flight).
    # ``frames`` None, or ``frames_rev`` equal to what is on disk: the frames
    # file already holds this buffer and only the status is written.
    with turn.save_mutex:
        if seq <= turn.saved_seq:
            return
        same = frames is None or (frames_rev is not None and frames_rev == turn.saved_frames_rev)
        _store.save(status, None if same else frames, dropped)
        turn.saved_seq = seq
        if frames_rev is not None:
            turn.saved_frames_rev = frames_rev


async def _checkpoint_now(turn: _Turn) -> None:
    async with _lock:
        turn.snap_seq += 1
        seq = turn.snap_seq
        status = {**turn.status(), "subscribers": 0, "headers": dict(turn.headers),
                  "boot_id": _BOOT_ID, "pid": os.getpid()}
        rev = turn.frames_rev
        # saved_frames_rev only grows, so "already on disk" seen here is
        # still true when the write runs.
        frames = None if rev == turn.saved_frames_rev else list(turn.frames)
        dropped = turn.dropped
    try:
        await asyncio.get_running_loop().run_in_executor(
            _CHECKPOINT_POOL, _save_sync, turn, seq, status, frames, dropped, rev)
    except Exception as exc:  # noqa: BLE001 — persistence must never break a turn
        logger.warning(f"📡 CHAT_TURN_RELAY: checkpoint failed for "
                       f"{turn.conversation_id[:8]}: {exc!r}")


def _from_record(rec: Dict[str, Any]) -> Dict[str, Any]:
    """Public status for a disk record.  A record still marked active that
    another server process wrote was interrupted by a restart."""
    st = {k: rec.get(k) for k in _STATUS_KEYS}
    st["subscribers"] = 0
    st["held"] = False
    st["hold_reasons"] = []
    st["awaiting_apply"] = False
    st["persisted"] = True
    # True on a record the boot sweep already closed
    # (chat_turn_store.mark_interrupted).
    st["interrupted"] = bool(rec.get("interrupted"))
    if rec.get("active"):
        st["active"] = False
        st["cancelled"] = True
        st["interrupted"] = True
        st["end_reason"] = st.get("end_reason") or "server_restart"
        st["error"] = st.get("error") or "the server stopped before this turn finished"
        st["finished_at"] = st.get("finished_at") or rec.get("saved_at")
    return st


def _disk_record(conversation_id: str) -> Optional[Dict[str, Any]]:
    try:
        return _store.load_status(conversation_id)
    except Exception as exc:  # noqa: BLE001
        logger.debug(f"📡 CHAT_TURN_RELAY: disk status unreadable: {exc!r}")
        return None


def _is_stream_end(frame: str) -> bool:
    try:
        return json.loads(frame[6:]).get("type") == "stream_end"
    except Exception:  # noqa: BLE001
        return False


# ── the pump ──────────────────────────────────────────────────────────────

async def _pump(turn: _Turn, source: AsyncIterator[str]) -> None:
    """Drive the source generator to completion, publishing every frame.

    Cancellation (Stop button, grace timer, supersede, shutdown) surfaces to
    subscribers as an explicit ``stream_end`` frame so a second window
    watching the same turn sees it end rather than hang.  An exception in
    the source is turned into the same client-visible error frame the
    keepalive wrapper would have produced — the wrapper no longer sees the
    source directly, so this responsibility moves here.
    """
    try:
        async for frame in source:
            await _publish(turn, frame)
    except asyncio.CancelledError:
        turn.cancelled = True
        turn.end_reason = turn.end_reason or "cancelled"
        await _publish(turn, _sse({"type": "stream_end", "reason": "cancelled"}))
        # Do not re-raise: the pump task is the unit being cancelled and
        # its cleanup below is the whole point.  Swallowing here cannot mask
        # anything — nobody awaits the pump task's result.
    except (KeyboardInterrupt, SystemExit, GeneratorExit):
        raise
    # BaseException, not Exception: some failures are BaseExceptions on
    # purpose (ServiceInfraError, so memory's ``except Exception`` handlers
    # cannot guess around an outage).  One reaching here uncaught used to
    # kill the pump task with nothing published, and the client saw a 200
    # with an empty event stream.
    except BaseException as exc:  # noqa: BLE001 — wraps the entire chat stream
        logger.error(f"📡 CHAT_TURN_RELAY: turn for {turn.conversation_id[:8]} raised: {exc!r}",
                     exc_info=True)
        from app.utils.error_handlers import sanitize_client_error
        turn.error = sanitize_client_error(exc)
        turn.end_reason = "error"
        await _publish(turn, _sse({"error": turn.error, "error_type": "stream_error"}))
        await _publish(turn, _sse({"type": "stream_end"}))
    else:
        # The source returned normally after reporting an error (_note_error).
        if turn.error and not turn.end_reason:
            turn.end_reason = "error"
        turn.end_reason = turn.end_reason or "completed"
    finally:
        if hasattr(source, "aclose"):
            try:
                await source.aclose()  # type: ignore[union-attr]
            except Exception:  # noqa: BLE001
                pass
        await _finish(turn)


# ── public API ────────────────────────────────────────────────────────────

async def start_turn(
    conversation_id: str,
    source: AsyncIterator[str],
    headers: Optional[Dict[str, str]] = None,
    server_authored: bool = False,
) -> str:
    """Begin a server-owned turn for ``conversation_id`` and return its id.

    One turn per conversation: a running turn is superseded (cancelled) by
    a new submission, which is what the user asked for by submitting.
    ``headers`` are the per-response headers the original ``/api/chat``
    reply would have carried (model attribution); the reattach endpoint
    serves them again so a late client is told the same truth.
    """
    turn = _Turn(conversation_id, headers, server_authored)
    async with _lock:
        prev = _turns.get(conversation_id)
        _turns[conversation_id] = turn
    if prev is not None:
        if prev.retention_task and not prev.retention_task.done():
            prev.retention_task.cancel()
        if not prev.done and prev.task and not prev.task.done():
            logger.info(f"📡 CHAT_TURN_RELAY: superseding running turn for {conversation_id[:8]}")
            prev.end_reason = "superseded"
            prev.task.cancel()
    turn.task = asyncio.create_task(_pump(turn, source), name=f"chat-turn-{conversation_id[:8]}")
    logger.debug(f"📡 CHAT_TURN_RELAY: started turn {turn.turn_id[:8]} for {conversation_id[:8]}")
    return turn.turn_id


def _arm_grace_locked(turn: _Turn) -> None:
    """Start the disconnect grace timer if the turn is running, unwatched,
    unheld and has none pending.  Caller holds ``_lock``."""
    if turn.done or turn.subscribers or turn.holds:
        return
    if turn.server_authored:
        # Started by the server with no viewer; its answer is saved to the
        # record whether or not anyone ever watches.
        return
    if turn.grace_task is not None and not turn.grace_task.done():
        return
    delay = _unwatched_grace_seconds() if turn.ran_tool else _grace_seconds()
    if delay is None:
        return
    turn.grace_task = asyncio.create_task(_grace_cancel(turn, delay))


async def _replay_from_disk(conversation_id: str) -> AsyncGenerator[str, None]:
    rec = await asyncio.to_thread(_disk_record, conversation_id)
    if rec is None:
        return
    data = await asyncio.to_thread(_store.load_frames, conversation_id, rec["turn_id"])
    if data is None:
        return
    if data.get("dropped"):
        yield _sse({"type": "relay_replay_truncated", "dropped_frames": data["dropped"]})
    frames = [f for f in data["frames"] if isinstance(f, str)]
    for frame in frames:
        yield frame
    # Interrupted by a restart: the record ends mid-turn.  End it explicitly
    # so the client finalises what it replayed instead of waiting forever.
    if not frames or not _is_stream_end(frames[-1]):
        yield _sse({"type": "stream_end", "reason": "interrupted"})


def handoff_marker(token: str) -> str:
    """The SSE comment that marks, in a stream already subscribed, the point
    a handoff subscriber took over from (see ``subscribe``)."""
    return f": ziya-handoff {token}\n\n"


async def subscribe(conversation_id: str,
                    handoff: Optional[str] = None) -> AsyncGenerator[str, None]:
    """Yield the turn's frames: buffered history first, then the live tail.

    With ``handoff`` (a token): no history.  The subscriber gets the live
    tail only, and ``handoff_marker(token)`` is put into every queue already
    subscribed, under the same lock hold that registers this one.  A reader
    of one of those streams that stops at the marker and continues from this
    subscriber has every frame exactly once.  The marker is a comment frame,
    never recorded, and ignored by readers that are not waiting for it.  A
    turn that is finished or not in memory yields nothing: the stream being
    handed off already carries all of it.

    Registration and the history snapshot happen under one lock hold, so
    the replay and the live queue partition the sequence exactly.  Leaving
    (client disconnect, or the turn ending) unregisters; if that leaves a
    running, un-held turn with no subscribers, the disconnect grace timer
    is armed.  A turn no longer in memory is replayed from its disk record.
    """
    q: asyncio.Queue = asyncio.Queue()
    async with _lock:
        turn = _turns.get(conversation_id)
        if turn is not None:
            if handoff is not None:
                if turn.done:
                    return
                marker = handoff_marker(handoff)
                for other in turn.subscribers:
                    other.put_nowait(marker)
            turn.subscribers.add(q)
            if turn.grace_task and not turn.grace_task.done():
                turn.grace_task.cancel()
                turn.grace_task = None
            history = [] if handoff is not None else list(turn.frames)
            dropped = 0 if handoff is not None else turn.dropped
            already_done = turn.done
            logger.debug(
                f"📡 CHAT_TURN_RELAY: subscriber for {conversation_id[:8]} "
                f"({len(turn.subscribers)} total, {len(history)} replayed)")
    if turn is None:
        if handoff is not None:
            return
        async for frame in _replay_from_disk(conversation_id):
            yield frame
        return
    try:
        if dropped:
            yield _sse({"type": "relay_replay_truncated", "dropped_frames": dropped})
        for frame in history:
            yield frame
        if already_done:
            return
        while True:
            frame = await q.get()
            if frame is _END:
                return
            yield frame
    finally:
        async with _lock:
            turn.subscribers.discard(q)
            _arm_grace_locked(turn)


async def _grace_cancel(turn: _Turn, delay: float) -> None:
    try:
        await asyncio.sleep(delay)
    except asyncio.CancelledError:
        return
    async with _lock:
        still_orphaned = (not turn.done and not turn.subscribers and not turn.holds)
    if still_orphaned and turn.task and not turn.task.done():
        logger.info(
            f"📡 CHAT_TURN_RELAY: no subscriber for {delay:.0f}s, cancelling turn "
            f"for {turn.conversation_id[:8]}")
        turn.end_reason = "unwatched"
        turn.task.cancel()


async def cancel_turn(conversation_id: str, reason: str = "stopped") -> bool:
    """Explicit stop.  True if a running turn was cancelled.

    Takes no lock and never suspends: it reads one dict entry on the loop's
    thread.  Behind ``_lock`` each cancel queued after every turn that was
    publishing a frame, so stopping a hundred children on a busy server
    took one loop turn apiece (2026-12-21)."""
    turn = _turns.get(conversation_id)
    if turn is None or turn.done or turn.task is None or turn.task.done():
        return False
    logger.info(f"📡 CHAT_TURN_RELAY: cancel ({reason}) for {conversation_id[:8]}")
    turn.end_reason = reason
    turn.task.cancel()
    return True


async def hold(conversation_id: str, reason: str) -> bool:
    """Suspend the disconnect grace timer while ``reason`` is outstanding.

    The consent runtime calls this when a tool call is waiting on a human,
    and tool execution around every tool call (``held``), so a turn parked
    on a decision or a long tool is never cancelled for having no viewer.
    A ``tool:`` reason also marks the turn as agentic (see the module
    docstring's grace rules) and checkpoints it promptly: a long tool wait
    is when a disconnect, and a restart, are most likely.
    Reasons are a set so overlapping holds compose; ``release`` the same
    reason to lift it.
    """
    async with _lock:
        turn = _turns.get(conversation_id)
        if turn is None or turn.done:
            return False
        turn.holds.add(reason)
        if reason.startswith(TOOL_HOLD_PREFIX):
            turn.ran_tool = True
            _schedule_checkpoint(turn, delay=0.0)
        if turn.grace_task and not turn.grace_task.done():
            turn.grace_task.cancel()
            turn.grace_task = None
    return True


@asynccontextmanager
async def held(conversation_id: Optional[str], reason: str) -> AsyncIterator[bool]:
    """Hold the turn for the duration of the block; yields whether it held.

    Used around tool execution: a tool call costs no model tokens, and a
    long one (``job_wait`` up to an hour) is exactly when a user closes the
    tab or loses the tunnel.  Without the hold, the disconnect grace timer
    cancelled the turn mid-wait and, once the finished-turn retention ran
    out, nothing on either side remembered it.  A no-op (yields False) with
    no conversation, no turn, or a finished turn; never raises from its own
    bookkeeping, so it cannot change a tool's outcome.
    """
    ok = False
    if conversation_id:
        try:
            ok = await hold(conversation_id, reason)
        except Exception as exc:  # noqa: BLE001
            logger.debug(f"📡 CHAT_TURN_RELAY: hold failed for {conversation_id[:8]}: {exc!r}")
    try:
        yield ok
    finally:
        if ok:
            try:
                await release(conversation_id, reason)  # type: ignore[arg-type]
            except Exception as exc:  # noqa: BLE001
                logger.debug(f"📡 CHAT_TURN_RELAY: release failed: {exc!r}")


async def release(conversation_id: str, reason: str) -> bool:
    async with _lock:
        turn = _turns.get(conversation_id)
        if turn is None:
            return False
        turn.holds.discard(reason)
        _arm_grace_locked(turn)
    return True


def status(conversation_id: str) -> Optional[Dict[str, Any]]:
    turn = _turns.get(conversation_id)
    if turn is not None:
        return turn.status()
    rec = _disk_record(conversation_id)
    return _from_record(rec) if rec else None


async def status_async(conversation_id: str) -> Optional[Dict[str, Any]]:
    """status for code on the event loop: a turn in memory is answered
    there, a disk record is read on a worker thread."""
    turn = _turns.get(conversation_id)
    if turn is not None:
        return turn.status()
    rec = await asyncio.to_thread(_disk_record, conversation_id)
    return _from_record(rec) if rec else None


def all_statuses() -> List[Dict[str, Any]]:
    """Status of every turn the relay knows: in memory (running, held, or
    retained after finishing) and, for conversations not in memory, the
    disk record.

    The reattach watcher used to ask only about the conversation the tab
    was showing, so after a reload a turn running in any OTHER
    conversation got no subscriber, hit the disconnect grace timer and
    was cancelled -- along with whatever tool wait it was parked in.  A
    reloaded tab reads this list once and resubscribes to all of them.
    """
    try:
        records = _store.list_statuses()
    except Exception as exc:  # noqa: BLE001
        logger.debug(f"📡 CHAT_TURN_RELAY: disk listing failed: {exc!r}")
        records = []
    return _merge_statuses(records)


def _merge_statuses(records: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """In-memory turns, plus the disk record of every conversation that has
    none in memory."""
    out = {t.conversation_id: t.status() for t in list(_turns.values())}
    for rec in records:
        cid = rec.get("conversation_id")
        if cid and cid not in out:
            out[cid] = _from_record(rec)
    return list(out.values())


async def all_statuses_async() -> List[Dict[str, Any]]:
    """all_statuses for code on the event loop.

    The disk listing reads and decrypts one file per retained turn (a week
    of them by default).  Run on the loop it stopped every request for
    seconds when other threads were busy (stall reports of 2026-12-04), so
    it runs on a worker thread; the in-memory turns are read on the loop.
    """
    try:
        records = await asyncio.to_thread(_store.list_statuses)
    except Exception as exc:  # noqa: BLE001
        logger.debug(f"📡 CHAT_TURN_RELAY: disk listing failed: {exc!r}")
        records = []
    return _merge_statuses(records)


def headers_for(conversation_id: str) -> Dict[str, str]:
    turn = _turns.get(conversation_id)
    if turn is not None:
        return dict(turn.headers)
    rec = _disk_record(conversation_id)
    hdrs = (rec or {}).get("headers")
    return dict(hdrs) if isinstance(hdrs, dict) else {}


async def turn_headers_async(conversation_id: str) -> Optional[Dict[str, str]]:
    """has_turn and headers_for in one answer, for code on the event loop:
    the turn's headers, or None when there is no turn.  One disk read, on a
    worker thread, where the two sync calls made two on the loop."""
    turn = _turns.get(conversation_id)
    if turn is not None:
        return dict(turn.headers)
    rec = await asyncio.to_thread(_disk_record, conversation_id)
    if rec is None:
        return None
    hdrs = rec.get("headers")
    return dict(hdrs) if isinstance(hdrs, dict) else {}


def has_turn(conversation_id: str) -> bool:
    return conversation_id in _turns or _disk_record(conversation_id) is not None


def active_conversation_ids() -> List[str]:
    """Conversations with a turn still running in this process, a turn
    parked in a diff-apply hold included."""
    return [cid for cid, t in list(_turns.items()) if not t.done]


def restart_blocking_conversation_ids() -> List[str]:
    """Conversations whose running turn a server restart would cost work
    (the update chip restarts only when there are none).

    Every running turn except one parked in a diff-apply hold.  That turn's
    response is complete and already saved, and what it waits for is a
    person; the diffs stay applicable after a restart, and applies made
    after it are reported to the next turn (apply_ledger.begin_turn)."""
    return [cid for cid, t in list(_turns.items())
            if not t.done and not t.awaiting_apply]


def apply_wait_idle_seconds() -> Optional[float]:
    """Seconds since the most recent diff-apply hold in this process
    started or had a diff applied; None when no running turn is in one."""
    stamps = [t.apply_wait_at for t in list(_turns.values())
              if not t.done and t.awaiting_apply and t.apply_wait_at]
    return time.time() - max(stamps) if stamps else None


def active_statuses() -> List[Dict[str, Any]]:
    """Status of every turn still running in this process.

    In memory only, so it is cheap enough to poll: browsers use it to find
    server-started turns and attach to them (spinner, live text, Stop).
    """
    return [t.status() for t in list(_turns.values()) if not t.done]


def idle_info(conversation_id: Optional[str]) -> Optional[Tuple[float, bool]]:
    """``(seconds since the last frame, held)`` for a server-authored turn
    running in this process; None for anything else.  A held turn is in a
    tool call or waiting on a person, which bounds its own wait."""
    turn = _turns.get(conversation_id) if conversation_id else None
    if turn is None or turn.done or not turn.server_authored:
        return None
    return time.time() - turn.last_frame_at, bool(turn.holds)


def frame_info(conversation_id: Optional[str]) -> Optional[Tuple[float, List[str]]]:
    """``(time of the last frame, hold reasons)`` for any turn running in
    this process, browser- or server-started; None otherwise.  Read by the
    tree status (app/utils/spawn_digest.py)."""
    turn = _turns.get(conversation_id) if conversation_id else None
    if turn is None or turn.done:
        return None
    return turn.last_frame_at, sorted(turn.holds)


def running_turn_origin(conversation_id: Optional[str]) -> Optional[bool]:
    """For a turn running in this process: True when the server started it,
    False when a browser did.  None when no turn is running.  Read by
    app/utils/work_class.py."""
    turn = _turns.get(conversation_id) if conversation_id else None
    if turn is None or turn.done:
        return None
    return bool(turn.server_authored)


# How long one watch request counts.  A hidden browser tab renews it at
# most once a minute (browsers throttle its timers), so this is longer.
WATCH_TTL_SECONDS = 150.0
_MAX_WATCH_IDS = 2000

# conversation_id -> time.monotonic() at which the watch lapses.
_watched: Dict[str, float] = {}


def note_watched(conversation_ids: Any, ttl: float = WATCH_TTL_SECONDS) -> int:
    """A browser follows these conversations' running server-authored turns
    without subscribing to them; each counts as viewed (``has_viewer``) for
    ``ttl`` seconds.  Returns how many were noted.

    A browser used to attach to every running server-started turn it knew.
    Each attach replays the turn from its first frame and the tab keeps its
    text for as long as it runs: a tab following 93 of them reached 3.6 GB
    of heap and died (death report of 2026-12-26).  The server saves such a
    turn's answer itself, so the one thing it needed the attach for was
    this answer.  Ids with no running server-authored turn are ignored.
    Called on the loop's thread.
    """
    now = time.monotonic()
    for cid in [c for c, lapse in _watched.items() if lapse <= now]:
        _watched.pop(cid, None)
    if not isinstance(conversation_ids, (list, tuple)):
        return 0
    noted = 0
    for cid in conversation_ids[:_MAX_WATCH_IDS]:
        if not isinstance(cid, str):
            continue
        turn = _turns.get(cid)
        if turn is None or turn.done or not turn.server_authored:
            continue
        _watched[cid] = now + ttl
        noted += 1
    return noted


def _is_watched(conversation_id: str) -> bool:
    lapse = _watched.get(conversation_id)
    return lapse is not None and lapse > time.monotonic()


def has_viewer(conversation_id: Optional[str]) -> bool:
    """False only for a running server-authored turn that no browser
    subscribes to or watches (``note_watched``).

    A browser-started turn always counts as viewed (it keeps its own
    disconnect grace timer).  The diff-apply hold asks this: with nobody
    following the turn there is nobody to click Apply.
    """
    turn = _turns.get(conversation_id) if conversation_id else None
    if turn is None or turn.done or not turn.server_authored:
        return True
    return bool(turn.subscribers) or _is_watched(conversation_id)


def halt_for_shutdown() -> List[str]:
    """The server is stopping.  Every turn still running is marked as ended
    by the stop, so its record says ``interrupted`` (resumable) and not
    ``stopped`` (a person's decision, which is never restarted), and the
    server-started ones are handed to the spawn supervisor, which resumes
    them after the restart (``spawn_supervisor.note_shutdown``).

    Not handed over: a turn a browser started (the browser saves that
    answer, so the record the resume would continue from is not the
    server's), and a turn that only waits for its diffs to be applied (its
    response is saved and what it waits for is a person).

    Sync and repeatable.  Called on the loop's thread, from ``shutdown_all``
    and, because a second Ctrl-C skips the lifespan shutdown, when uvicorn's
    ``serve()`` returns (app.main.start_server).  Never raises.  Returns the
    conversations handed over."""
    try:
        running = [t for t in list(_turns.values()) if not t.done]
        for t in running:
            if not t.end_reason:
                t.end_reason = "server_shutdown"
        handed = [(t.conversation_id, t.turn_id) for t in running
                  if t.server_authored and not t.awaiting_apply
                  and t.end_reason == "server_shutdown"]
        if not handed:
            return []
        from app.utils import spawn_supervisor
        noted = spawn_supervisor.note_shutdown(handed)
        logger.info(f"📡 CHAT_TURN_RELAY: {len(noted)} running turn(s) recorded to be "
                    f"resumed after the restart")
        return noted
    except Exception as exc:  # noqa: BLE001 -- the stop goes on regardless
        logger.warning(f"📡 CHAT_TURN_RELAY: could not record running turns at stop: {exc!r}")
        return []


def flush_unfinished_sync() -> List[str]:
    """Write the frames and status of every turn that has not finished.
    Callable from any thread; never raises.

    For a process about to be exited with a turn that never unwound
    (app/utils/exit_deadline.py).  That turn's pump did not reach its final
    checkpoint and ``shutdown_all`` cancelled the interval one, so without
    this the frames since the last save are lost.  The record stays
    ``active``, which the next start reads as interrupted by a restart.
    Returns the conversations written."""
    written: List[str] = []
    for turn in list(_turns.values()):
        if turn.done:
            continue
        for _attempt in range(3):          # the deque can change under the copy
            try:
                turn.snap_seq += 1
                status = {**turn.status(), "subscribers": 0, "headers": dict(turn.headers),
                          "boot_id": _BOOT_ID, "pid": os.getpid()}
                _save_sync(turn, turn.snap_seq, status, list(turn.frames), turn.dropped)
                written.append(turn.conversation_id)
                break
            except RuntimeError:
                continue
            except Exception as exc:  # noqa: BLE001
                logger.warning(f"📡 CHAT_TURN_RELAY: flush failed for "
                               f"{turn.conversation_id[:8]}: {exc!r}")
                break
    return written


async def shutdown_all() -> None:
    """Cancel every running turn.  Called from the server lifespan.  Each
    pump's final checkpoint records the turn as cancelled by shutdown, so
    a tab reattaching after the restart can still replay what it produced.
    The server-started ones are first handed to the spawn supervisor, which
    resumes them after the restart (``halt_for_shutdown``)."""
    halt_for_shutdown()
    async with _lock:
        turns = list(_turns.values())
    for t in turns:
        if not t.done:
            t.end_reason = "server_shutdown"
        for task in (t.task, t.grace_task, t.retention_task, t.checkpoint_task):
            if task and not task.done():
                task.cancel()
    # Give pumps a moment to publish their stream_end and finish.
    pending: List[asyncio.Task] = [t.task for t in turns if t.task and not t.task.done()]
    if pending:
        await asyncio.gather(*pending, return_exceptions=True)


def _reset_for_tests() -> None:
    _turns.clear()
    _watched.clear()
