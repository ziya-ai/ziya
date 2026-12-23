"""
Chat turn mux: several turns' streams over one HTTP response.

A browser allows six HTTP/1.1 connections per origin, shared by every tab of
a profile.  Each turn a browser watches held one of them for the whole turn
(``POST /api/chat`` or ``GET /api/chat/turn/{id}/stream``), so with six turns
attached every other request -- saves, loads, polls, further attaches --
waited in the browser's queue.  Reported 2026-11-20 as a deadlock with ~16
turns running: ``bulkSync timed out after 60000ms`` while the server answered
curl at once.

The mux is one long-lived response that carries the frames of any number of
turns.  The browser keeps a dedicated stream for the conversation on screen
(so that exchange stays its own row in the network inspector) and attaches
the others here (design/chat-turn-mux.md).

Protocol
--------
``GET  /api/chat/turns/mux``                  open; ``X-Ziya-Mux-Id`` names it
``POST /api/chat/turns/mux/{mux_id}/attach``  ``{attach_id, conversation_id}``
``POST /api/chat/turns/mux/{mux_id}/detach``  ``{attach_id}``

``attach`` with ``handoff: <token>`` moves a stream the client already
reads (its own ``POST /api/chat``, or a dedicated reattach) onto the mux:
no replay, and a ``: ziya-handoff <token>`` comment in the old stream marks
where the mux takes over.  The open response's ``X-Ziya-Mux-Handoff: 1``
says the server supports it.

The stream is SSE.  Each relay frame is wrapped, unmodified, as::

    data: {"a": "<attach_id>", "f": "<the frame exactly as the relay sent it>"}

and a turn's stream ends with ``data: {"a": "<attach_id>", "end": true}``.
``attach_id`` is chosen by the client, so it can register its reader before
the attach request is sent and no frame can arrive unrouted.  The attach
response carries the turn's per-response headers (model attribution, the
server-authored message id) that the dedicated stream would have carried.

Every attach is an ordinary ``chat_turn_relay.subscribe``: the turn counts
the mux as a subscriber for its disconnect grace timer and for
``has_viewer``, and closing the mux removes all of its subscriptions, exactly
as closing that many dedicated streams would.  The relay is not changed.

A client must not send ``Accept: text/event-stream`` here (nor does the
dedicated reattach): StreamingMiddleware rewrites such responses.

WebSocket transport
-------------------
``WS /ws/chat/turns/mux`` carries the same mux over a WebSocket, which a
browser does not count against the six HTTP connections.  The SSE mux
holds one of the six per tab, and the conversation on screen another, so
three tabs with long-running turns left no connection to load the page
with (reported 2026-12-18: the page never loaded from ``localhost`` and
loaded from ``127.0.0.1``, a separate pool).  The browser uses the socket
when it can and the SSE mux otherwise.

Server to client: text messages holding whole frames of the SSE mux
stream, unchanged (envelopes, ``end``, ``: keepalive``), plus the answer
to each attach::

    data: {"re": "<attach_id>", "status": 200, "headers": {...}}

``status`` and ``headers`` are what the HTTP attach answers with (404 no
turn, 409 id in use, 429 full, 422 malformed); a refusal adds ``error``.

Client to server, JSON text messages::

    {"op": "attach", "attach_id": ..., "conversation_id": ..., "handoff"?: ...}
    {"op": "detach", "attach_id": ...}
    {"op": "view", "conversation_id": ... or null}

``view`` names the conversation on screen in that tab.  The mux records it
(``viewed_conversations``); app/utils/work_class.py reads it to decide
which turn a person is waiting on, and the writer below sends that turn's
frames first.

Ops are handled one at a time in the order sent, so a detach sent after an
attach always finds that attach's pump.  Attach and detach travel on the
socket, so they cannot wait behind a full HTTP pool either.

Write order
-----------
Each attach has its own bounded lane, so its frames keep their order.  The
writer sends, in this order: attach answers; frames of the conversation the
tab has on screen; then the other lanes in turn, one frame each.  A tab
attaches every running turn with a full replay (the reload sweep, the
server-turn poll), and when all of it went through one first-come queue
the turn just opened waited behind every other turn's replay, its attach
answer included: up to minutes on a loaded server (2026-12-21).
"""
from __future__ import annotations

import asyncio
import json
import time
import uuid
from collections import deque
from typing import Any, AsyncGenerator, Deque, Dict, List, Optional, Tuple

from fastapi import APIRouter, WebSocket, WebSocketDisconnect
from fastapi.responses import JSONResponse, StreamingResponse
from pydantic import BaseModel, Field, ValidationError

from app.agents import chat_turn_relay
from app.middleware.origin_guard import is_websocket_origin_allowed
from app.utils.logging_utils import logger

WS_PATH = "/ws/chat/turns/mux"
# WebSocket close codes: policy violation (origin), try again later (full).
WS_CLOSE_ORIGIN = 1008
WS_CLOSE_FULL = 1013

MUX_ID_HEADER = "X-Ziya-Mux-Id"
# On the open response: this server takes ``handoff`` on attach.  A client
# must not hand a stream off to a server that would replay instead.
MUX_HANDOFF_HEADER = "X-Ziya-Mux-Handoff"

MAX_MUXES = 32            # open at once in this process
MAX_ATTACHES = 64         # per mux
# Frames buffered per attach.  Bounded so a replay of a long turn (up to
# 16 MB in the relay) is pulled at the client's pace instead of being copied
# whole into memory; a pump waits while its lane is full.
LANE_FRAMES = 32
# Frames written per chunk when several are waiting.
COALESCE_FRAMES = 64
KEEPALIVE_SECONDS = 15.0
# A mux whose response body was never started (the client went away between
# the headers and the first read) is dropped after this long.
UNSTARTED_TTL_SECONDS = 30.0

_KEEPALIVE = ": keepalive\n\n"


class _Mux:
    __slots__ = ("mux_id", "lanes", "control", "wake", "turn", "pumps", "closed", "started",
                 "created", "viewed")

    def __init__(self) -> None:
        self.mux_id = uuid.uuid4().hex
        # attach id -> (conversation id, that attach's frames)
        self.lanes: Dict[str, Tuple[str, asyncio.Queue]] = {}
        # Attach answers: sent before any frame, never waited for.
        self.control: Deque[str] = deque()
        self.wake = asyncio.Event()
        # Where the next round over the background lanes starts.
        self.turn = 0
        self.pumps: Dict[str, "asyncio.Task[None]"] = {}
        self.closed = False
        self.started = False
        self.created = time.monotonic()
        # The conversation on screen in this tab: None until the tab says,
        # "" when it says none is.
        self.viewed: Optional[str] = None


_muxes: Dict[str, _Mux] = {}


def _envelope(attach_id: str, frame: str) -> str:
    return "data: " + json.dumps({"a": attach_id, "f": frame}, ensure_ascii=False) + "\n\n"


def _end(attach_id: str, error: Optional[str] = None) -> str:
    payload = {"a": attach_id, "end": True}
    if error:
        payload["error"] = error
    return "data: " + json.dumps(payload) + "\n\n"


async def _pump(mux: _Mux, attach_id: str, conversation_id: str,
                handoff: Optional[str] = None) -> None:
    """Copy one turn's frames into the mux until the turn ends or the
    attach is cancelled."""
    gen = (chat_turn_relay.subscribe(conversation_id) if handoff is None
           else chat_turn_relay.subscribe(conversation_id, handoff=handoff))
    try:
        async for frame in gen:
            await _put(mux, attach_id, _envelope(attach_id, frame))
        await _put(mux, attach_id, _end(attach_id))
    except asyncio.CancelledError:
        raise
    except Exception as exc:  # noqa: BLE001 -- one turn's fault must not end the mux
        logger.warning(f"📡 CHAT_TURN_MUX: pump for {conversation_id[:8]} failed: {exc!r}")
        await _put(mux, attach_id, _end(attach_id, error=str(exc)))
    finally:
        if mux.pumps.get(attach_id) is asyncio.current_task():
            mux.pumps.pop(attach_id, None)
        # Unsubscribes from the relay now rather than when the generator is
        # collected (a cancel that lands on the put above leaves it suspended).
        await gen.aclose()


async def _put(mux: _Mux, attach_id: str, text: str) -> None:
    """Add a frame to the attach's lane, waiting while it is full."""
    lane = mux.lanes.get(attach_id)
    if lane is None:
        return                       # detached: the client no longer reads it
    await lane[1].put(text)
    mux.wake.set()


def _send_control(mux: _Mux, text: str) -> None:
    """An attach answer: written before any frame, and never waited for, so
    the op loop is not held behind a busy turn."""
    mux.control.append(text)
    mux.wake.set()


def _drain(queue: asyncio.Queue, parts: List[str]) -> None:
    while len(parts) < COALESCE_FRAMES and not queue.empty():
        parts.append(queue.get_nowait())


def _take(mux: _Mux) -> str:
    """The next chunk to write, '' when nothing is waiting.  Attach answers,
    then the viewed conversation's frames; only when it has none waiting,
    the other lanes in turn, one frame each."""
    parts: List[str] = []
    while mux.control:
        parts.append(mux.control.popleft())
    viewed = mux.viewed
    others: List[asyncio.Queue] = []
    viewed_sent = False
    for attach_id, (conversation_id, queue) in list(mux.lanes.items()):
        if queue.empty():
            if attach_id not in mux.pumps:
                mux.lanes.pop(attach_id, None)       # its end frame has gone out
            continue
        if viewed and conversation_id == viewed:
            _drain(queue, parts)
            viewed_sent = True
        else:
            others.append(queue)
    if others and not viewed_sent:
        start = mux.turn % len(others)
        mux.turn += 1
        ring = others[start:] + others[:start]
        while len(parts) < COALESCE_FRAMES and ring:
            ring = [q for q in ring if not q.empty()]
            for queue in ring:
                if len(parts) >= COALESCE_FRAMES:
                    break
                parts.append(queue.get_nowait())
    return "".join(parts)


async def _stream(mux: _Mux) -> AsyncGenerator[str, None]:
    mux.started = True
    try:
        # Something to write at once, so the client's fetch resolves.
        yield f": mux {mux.mux_id}\n\n"
        while True:
            # Let the pumps the last chunk made room for refill their lanes
            # first, so a replaying viewed turn is seen as waiting and is
            # not interleaved with background chunks.
            await asyncio.sleep(0)
            item = _take(mux)
            if not item:
                mux.wake.clear()
                try:
                    await asyncio.wait_for(mux.wake.wait(), KEEPALIVE_SECONDS)
                except asyncio.TimeoutError:
                    yield _KEEPALIVE
                continue
            yield item
    finally:
        await _close(mux)


async def _close(mux: _Mux) -> None:
    if mux.closed:
        return
    mux.closed = True
    _muxes.pop(mux.mux_id, None)
    pumps = list(mux.pumps.values())
    mux.pumps.clear()
    for task in pumps:
        task.cancel()
    if pumps:
        await asyncio.gather(*pumps, return_exceptions=True)
    mux.lanes.clear()
    logger.debug(f"📡 CHAT_TURN_MUX: closed {mux.mux_id[:8]} ({len(pumps)} attached)")


def _prune_unstarted() -> None:
    now = time.monotonic()
    for mux in list(_muxes.values()):
        if not mux.started and now - mux.created > UNSTARTED_TTL_SECONDS:
            mux.closed = True
            _muxes.pop(mux.mux_id, None)


def open_count() -> int:
    return len(_muxes)


def attached_conversations() -> int:
    return sum(len(m.pumps) for m in _muxes.values())


def viewed_conversations() -> set:
    """Conversations some open tab has on screen."""
    return {m.viewed for m in _muxes.values() if m.viewed}


def view_known() -> bool:
    """Whether any open tab has said what it has on screen."""
    return any(m.viewed is not None for m in _muxes.values())


# -- routes -------------------------------------------------------------------

router = APIRouter()


class AttachBody(BaseModel):
    attach_id: str = Field(min_length=1, max_length=64)
    conversation_id: str = Field(min_length=1, max_length=200)
    # Take over from a stream the client already reads: live tail only, and
    # a marker in that stream (chat_turn_relay.subscribe).  The token goes
    # into an SSE comment line, hence the alphabet.
    handoff: Optional[str] = Field(default=None, pattern=r"^[a-z0-9]{1,32}$")


class DetachBody(BaseModel):
    attach_id: str = Field(min_length=1, max_length=64)


@router.get("/api/chat/turns/mux")
async def open_mux():
    """Open a mux stream.  See the module docstring."""
    _prune_unstarted()
    if len(_muxes) >= MAX_MUXES:
        return JSONResponse({"error": "too many mux streams open"}, status_code=429)
    mux = _Mux()
    _muxes[mux.mux_id] = mux
    return StreamingResponse(
        _stream(mux),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "X-Accel-Buffering": "no",
            "X-Content-Type-Options": "nosniff",
            MUX_ID_HEADER: mux.mux_id,
            MUX_HANDOFF_HEADER: "1",
        },
    )


async def _attach(mux_id: str, body: AttachBody) -> Tuple[int, Dict[str, Any], Dict[str, str]]:
    """Attach on either transport: ``(status, payload, turn headers)``.
    200 means the pump is registered and running."""
    # Read first: nothing may await between the checks below and the pump
    # being registered.
    turn_headers = await chat_turn_relay.turn_headers_async(body.conversation_id)
    mux = _muxes.get(mux_id)
    if mux is None or mux.closed:
        return 410, {"error": "mux stream is closed"}, {}
    if turn_headers is None:
        # Same answer as the dedicated stream endpoint.
        return 404, {"error": "no turn for conversation"}, {}
    if body.attach_id in mux.pumps:
        return 409, {"error": "attach_id already in use"}, {}
    if len(mux.pumps) >= MAX_ATTACHES:
        return 429, {"error": "too many turns attached"}, {}
    mux.lanes[body.attach_id] = (body.conversation_id, asyncio.Queue(maxsize=LANE_FRAMES))
    mux.pumps[body.attach_id] = asyncio.create_task(
        _pump(mux, body.attach_id, body.conversation_id, body.handoff),
        name=f"chat-mux-{body.conversation_id[:8]}")
    return (200, {"attach_id": body.attach_id, "conversation_id": body.conversation_id},
            turn_headers)


async def _detach(mux_id: str, attach_id: str) -> bool:
    mux = _muxes.get(mux_id)
    task = mux.pumps.pop(attach_id, None) if mux is not None else None
    if task is None:
        return False
    task.cancel()
    await asyncio.gather(task, return_exceptions=True)
    # Frames still waiting are for a reader the client has dropped.
    mux.lanes.pop(attach_id, None)
    return True


@router.post("/api/chat/turns/mux/{mux_id}/attach")
async def attach(mux_id: str, body: AttachBody):
    """Start copying a turn's frames (replay, then live) into the mux."""
    status, payload, turn_headers = await _attach(mux_id, body)
    if status != 200:
        return JSONResponse(payload, status_code=status)
    return JSONResponse(payload, headers=turn_headers)


@router.post("/api/chat/turns/mux/{mux_id}/detach")
async def detach(mux_id: str, body: DetachBody):
    """Stop copying one turn.  The turn itself is not stopped."""
    return JSONResponse({"detached": await _detach(mux_id, body.attach_id)})


# -- WebSocket transport ------------------------------------------------------

def _reply(attach_id: str, status: int, headers: Optional[Dict[str, str]] = None,
           error: Optional[str] = None) -> str:
    """The answer to one attach op, framed like every other mux frame."""
    payload: Dict[str, Any] = {"re": attach_id, "status": status}
    if headers:
        payload["headers"] = headers
    if error:
        payload["error"] = error
    return "data: " + json.dumps(payload, ensure_ascii=False) + "\n\n"


async def _ws_op(mux: _Mux, data: Any) -> None:
    """One client message.  A malformed one is answered, not fatal."""
    if not isinstance(data, dict):
        return
    op = data.get("op")
    if op == "attach":
        fields = {k: data[k] for k in ("attach_id", "conversation_id", "handoff") if k in data}
        try:
            body = AttachBody(**fields)
        except ValidationError:
            _send_control(mux, _reply(str(data.get("attach_id", ""))[:64], 422,
                                      error="malformed attach"))
            return
        status, payload, turn_headers = await _attach(mux.mux_id, body)
        _send_control(mux, _reply(body.attach_id, status, turn_headers,
                                  None if status == 200 else payload.get("error")))
    elif op == "detach":
        attach_id = data.get("attach_id")
        if isinstance(attach_id, str):
            await _detach(mux.mux_id, attach_id)
    elif op == "view":
        viewed = data.get("conversation_id")
        mux.viewed = viewed[:200] if isinstance(viewed, str) else ""
        mux.wake.set()               # the writer re-orders by the new view


async def _ws_write(websocket: WebSocket, mux: _Mux) -> None:
    """The socket's only writer: the mux stream, one text message per chunk."""
    async for chunk in _stream(mux):
        await websocket.send_text(chunk)


async def _ws_shutdown(websocket: WebSocket, mux: _Mux, writer: "asyncio.Task[None]") -> None:
    writer.cancel()
    await asyncio.gather(writer, return_exceptions=True)
    await _close(mux)
    try:
        await websocket.close()
    except Exception:  # noqa: BLE001 -- already closed by the client
        pass


@router.websocket(WS_PATH)
async def mux_socket(websocket: WebSocket):
    """The mux over a WebSocket.  See the module docstring."""
    # WebSocket upgrades bypass OriginGuardMiddleware (http scope only).
    if not is_websocket_origin_allowed(websocket):
        await websocket.close(code=WS_CLOSE_ORIGIN)
        return
    _prune_unstarted()
    if len(_muxes) >= MAX_MUXES:
        await websocket.close(code=WS_CLOSE_FULL)
        return
    await websocket.accept()
    mux = _Mux()
    _muxes[mux.mux_id] = mux
    writer = asyncio.create_task(_ws_write(websocket, mux), name=f"chat-mux-ws-{mux.mux_id[:8]}")

    def _writer_done(task: "asyncio.Task[None]") -> None:
        # A send that failed for any reason other than this handler ending:
        # close the socket so the read below ends too.
        if not task.cancelled() and task.exception() is not None:
            logger.debug(f"📡 CHAT_TURN_MUX: socket {mux.mux_id[:8]} send failed: {task.exception()!r}")
            asyncio.ensure_future(_ws_shutdown(websocket, mux, task))

    writer.add_done_callback(_writer_done)
    try:
        while True:
            await _ws_op(mux, await websocket.receive_json())
    except WebSocketDisconnect:
        pass
    except Exception as exc:  # noqa: BLE001 -- a message that was not JSON, or a dead socket
        logger.debug(f"📡 CHAT_TURN_MUX: socket {mux.mux_id[:8]} ended: {exc!r}")
    finally:
        # Shielded: cancelling this handler (server stopping) must not leave
        # the mux's relay subscriptions behind.
        await asyncio.shield(_ws_shutdown(websocket, mux, writer))


def _reset_for_tests() -> None:
    _muxes.clear()
