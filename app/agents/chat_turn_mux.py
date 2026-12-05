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
"""
from __future__ import annotations

import asyncio
import json
import time
import uuid
from typing import AsyncGenerator, Dict, Optional

from fastapi import APIRouter
from fastapi.responses import JSONResponse, StreamingResponse
from pydantic import BaseModel, Field

from app.agents import chat_turn_relay
from app.utils.logging_utils import logger

MUX_ID_HEADER = "X-Ziya-Mux-Id"
# On the open response: this server takes ``handoff`` on attach.  A client
# must not hand a stream off to a server that would replay instead.
MUX_HANDOFF_HEADER = "X-Ziya-Mux-Handoff"

MAX_MUXES = 32            # open at once in this process
MAX_ATTACHES = 64         # per mux
# Frames buffered for the response.  Bounded so a replay of a long turn
# (up to 16 MB in the relay) is pulled at the client's pace instead of being
# copied whole into this queue, and so one busy turn cannot starve the rest.
QUEUE_FRAMES = 256
# Frames written per chunk when several are waiting.
COALESCE_FRAMES = 64
KEEPALIVE_SECONDS = 15.0
# A mux whose response body was never started (the client went away between
# the headers and the first read) is dropped after this long.
UNSTARTED_TTL_SECONDS = 30.0

_KEEPALIVE = ": keepalive\n\n"


class _Mux:
    __slots__ = ("mux_id", "queue", "pumps", "closed", "started", "created")

    def __init__(self) -> None:
        self.mux_id = uuid.uuid4().hex
        self.queue: asyncio.Queue = asyncio.Queue(maxsize=QUEUE_FRAMES)
        self.pumps: Dict[str, "asyncio.Task[None]"] = {}
        self.closed = False
        self.started = False
        self.created = time.monotonic()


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
            await mux.queue.put(_envelope(attach_id, frame))
        await mux.queue.put(_end(attach_id))
    except asyncio.CancelledError:
        raise
    except Exception as exc:  # noqa: BLE001 -- one turn's fault must not end the mux
        logger.warning(f"📡 CHAT_TURN_MUX: pump for {conversation_id[:8]} failed: {exc!r}")
        await mux.queue.put(_end(attach_id, error=str(exc)))
    finally:
        if mux.pumps.get(attach_id) is asyncio.current_task():
            mux.pumps.pop(attach_id, None)
        # Unsubscribes from the relay now rather than when the generator is
        # collected (a cancel that lands on the put above leaves it suspended).
        await gen.aclose()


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
    logger.debug(f"📡 CHAT_TURN_MUX: closed {mux.mux_id[:8]} ({len(pumps)} attached)")


async def _stream(mux: _Mux) -> AsyncGenerator[str, None]:
    mux.started = True
    try:
        # Something to write at once, so the client's fetch resolves.
        yield f": mux {mux.mux_id}\n\n"
        queue = mux.queue
        while True:
            try:
                item = queue.get_nowait()
            except asyncio.QueueEmpty:
                try:
                    item = await asyncio.wait_for(queue.get(), KEEPALIVE_SECONDS)
                except asyncio.TimeoutError:
                    yield _KEEPALIVE
                    continue
            # Several frames waiting go out as one chunk.
            if not queue.empty():
                parts = [item]
                while len(parts) < COALESCE_FRAMES:
                    try:
                        parts.append(queue.get_nowait())
                    except asyncio.QueueEmpty:
                        break
                item = "".join(parts)
            yield item
    finally:
        await _close(mux)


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


@router.post("/api/chat/turns/mux/{mux_id}/attach")
async def attach(mux_id: str, body: AttachBody):
    """Start copying a turn's frames (replay, then live) into the mux."""
    # Read first: nothing may await between the checks below and the pump
    # being registered.
    turn_headers = await chat_turn_relay.turn_headers_async(body.conversation_id)
    mux = _muxes.get(mux_id)
    if mux is None or mux.closed:
        return JSONResponse({"error": "mux stream is closed"}, status_code=410)
    if turn_headers is None:
        # Same answer as the dedicated stream endpoint.
        return JSONResponse({"error": "no turn for conversation"}, status_code=404)
    if body.attach_id in mux.pumps:
        return JSONResponse({"error": "attach_id already in use"}, status_code=409)
    if len(mux.pumps) >= MAX_ATTACHES:
        return JSONResponse({"error": "too many turns attached"}, status_code=429)
    mux.pumps[body.attach_id] = asyncio.create_task(
        _pump(mux, body.attach_id, body.conversation_id, body.handoff),
        name=f"chat-mux-{body.conversation_id[:8]}")
    return JSONResponse(
        {"attach_id": body.attach_id, "conversation_id": body.conversation_id},
        headers=turn_headers,
    )


@router.post("/api/chat/turns/mux/{mux_id}/detach")
async def detach(mux_id: str, body: DetachBody):
    """Stop copying one turn.  The turn itself is not stopped."""
    mux = _muxes.get(mux_id)
    task = mux.pumps.pop(body.attach_id, None) if mux is not None else None
    if task is None:
        return JSONResponse({"detached": False})
    task.cancel()
    await asyncio.gather(task, return_exceptions=True)
    return JSONResponse({"detached": True})


def _reset_for_tests() -> None:
    _muxes.clear()
