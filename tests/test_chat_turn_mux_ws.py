"""
The chat turn mux over a WebSocket (app/agents/chat_turn_mux.py, WS_PATH).

Reported 2026-12-18: with many long-running turns the page "never loaded"
from ``localhost`` and loaded from ``127.0.0.1``.  The server was answering;
the browser's six HTTP connections per origin were all held by streams (one
SSE mux per tab, plus one dedicated stream for the conversation on screen).
A browser does not count a WebSocket against those six, so the mux is also
served on one, with attach and detach sent on the socket itself.

Driven like tests/test_chat_turn_mux.py: the real handler runs against the
real relay in this loop, with a socket object that records what is sent.
One test goes through Starlette's TestClient to prove the route is mounted
on the router the server includes and that the origin check is applied.

What must hold:
  * a turn read through the socket is exactly what ``subscribe`` gives;
  * an attach is answered on the socket with the HTTP attach's status and
    headers, and refusals do not end the socket;
  * detach, and the socket closing, unsubscribe without stopping the turn;
  * the SSE mux still works (the fallback).
"""
import asyncio
import json
from typing import Any, Dict, List, Optional

import pytest
from fastapi import FastAPI, WebSocketDisconnect
from fastapi.testclient import TestClient

import app.agents.chat_turn_mux as mux_mod
import app.agents.chat_turn_relay as relay


def sse(payload) -> str:
    return f"data: {json.dumps(payload)}\n\n"


END = sse({"type": "stream_end"})


async def gen_from(frames: List[str], gate: asyncio.Event = None, gate_after: int = None):
    for i, f in enumerate(frames):
        if gate is not None and gate_after is not None and i == gate_after:
            await gate.wait()
        yield f
        await asyncio.sleep(0)


async def direct(conversation_id: str) -> List[str]:
    return [f async for f in relay.subscribe(conversation_id)]


class Socket:
    """What the handler needs of a Starlette WebSocket, and a demultiplexer
    of what it sends."""

    def __init__(self, origin: Optional[str] = "http://localhost:6969"):
        self.headers = {"origin": origin} if origin else {}
        self.accepted = False
        self.closed_with: Optional[int] = None
        self.inbox: asyncio.Queue = asyncio.Queue()
        self.messages: List[str] = []
        self.frames: Dict[str, List[str]] = {}
        self.ended: Dict[str, dict] = {}
        self.replies: Dict[str, dict] = {}
        self.keepalives = 0
        self.task: Optional[asyncio.Task] = None

    async def accept(self):
        self.accepted = True

    async def close(self, code: int = 1000):
        if self.closed_with is None:
            self.closed_with = code

    async def receive_json(self):
        item = await self.inbox.get()
        if item is None:
            raise WebSocketDisconnect(1001)
        if isinstance(item, Exception):
            raise item
        return item

    async def send_text(self, text: str):
        self.messages.append(text)
        # Every message is a whole number of frames.
        assert text.endswith("\n\n"), text
        for frame in text.split("\n\n")[:-1]:
            if frame.startswith(":"):
                self.keepalives += frame.startswith(": keepalive")
                continue
            assert frame.startswith("data: "), frame
            env = json.loads(frame[6:])
            if "re" in env:
                self.replies[env["re"]] = env
            elif env.get("end"):
                self.ended[env["a"]] = env
            else:
                self.frames.setdefault(env["a"], []).append(env["f"])

    # -- the client's side --
    async def connect(self):
        self.task = asyncio.create_task(mux_mod.mux_socket(self))
        await self.until(lambda: self.accepted or self.closed_with is not None)
        return self

    def send(self, message: Any):
        self.inbox.put_nowait(message)

    async def attach(self, attach_id: str, conversation_id: str, **extra) -> dict:
        self.send({"op": "attach", "attach_id": attach_id, "conversation_id": conversation_id, **extra})
        await self.until(lambda: attach_id in self.replies)
        return self.replies[attach_id]

    async def until(self, cond, timeout=3.0):
        deadline = asyncio.get_event_loop().time() + timeout
        while not cond():
            if asyncio.get_event_loop().time() > deadline:
                raise AssertionError("condition not reached")
            await asyncio.sleep(0.005)

    async def leave(self):
        """The browser closed the socket."""
        self.send(None)
        await asyncio.wait_for(self.task, 3.0)


@pytest.fixture(autouse=True)
def _clean():
    relay._reset_for_tests()
    mux_mod._reset_for_tests()
    yield
    relay._reset_for_tests()
    mux_mod._reset_for_tests()


@pytest.mark.asyncio
async def test_two_turns_over_one_socket_are_what_dedicated_streams_give():
    gate = asyncio.Event()
    a = [sse({"content": f"a{i} "}) for i in range(40)] + [sse({"type": "tool_start"}), END]
    b = ['data: {"t": "日本語 \\"q\\""}\n\n', "data: first\ndata: second\n\n", ": a comment\n\n", END]
    await relay.start_turn("conv-a", gen_from(a, gate, 0))
    await relay.start_turn("conv-b", gen_from(b, gate, 0))
    da, db = asyncio.create_task(direct("conv-a")), asyncio.create_task(direct("conv-b"))
    s = await Socket().connect()
    assert (await s.attach("1", "conv-a"))["status"] == 200
    assert (await s.attach("2", "conv-b"))["status"] == 200
    turns = [relay._turns["conv-a"], relay._turns["conv-b"]]
    await s.until(lambda: all(len(t.subscribers) == 2 for t in turns))
    gate.set()
    await s.until(lambda: {"1", "2"} <= set(s.ended))
    assert s.frames["1"] == await da == a
    assert s.frames["2"] == await db == b
    assert "error" not in s.ended["1"]
    await s.leave()


@pytest.mark.asyncio
async def test_the_attach_answer_carries_the_turn_headers():
    hdrs = {"X-Ziya-Model": "m-1", "X-Ziya-Server-Message-Id": "msg-9"}
    await relay.start_turn("conv-a", gen_from([END]), headers=hdrs)
    s = await Socket().connect()
    reply = await s.attach("1", "conv-a")
    assert reply == {"re": "1", "status": 200, "headers": hdrs}
    await s.leave()


@pytest.mark.asyncio
async def test_refusals_are_answered_and_the_socket_carries_on(monkeypatch):
    gate = asyncio.Event()
    await relay.start_turn("conv-a", gen_from([sse({"n": 1}), END], gate, 0))
    s = await Socket().connect()
    assert (await s.attach("none", "no-such-conversation"))["status"] == 404
    assert (await s.attach("1", "conv-a"))["status"] == 200
    s.replies.pop("1")
    assert (await s.attach("1", "conv-a"))["status"] == 409           # id in use
    s.send({"op": "attach", "attach_id": "bad"})                       # no conversation
    await s.until(lambda: "bad" in s.replies)
    assert s.replies["bad"]["status"] == 422 and s.replies["bad"]["error"]
    s.send({"op": "nonsense"})
    s.send(["not", "an", "object"])
    monkeypatch.setattr(mux_mod, "MAX_ATTACHES", 1)
    assert (await s.attach("2", "conv-a"))["status"] == 429
    # After all of that the first attach still delivers its turn.
    gate.set()
    await s.until(lambda: "1" in s.ended)
    assert s.frames["1"] == [sse({"n": 1}), END]
    assert s.closed_with is None
    await s.leave()


@pytest.mark.asyncio
async def test_detach_unsubscribes_that_turn_only_and_does_not_stop_it():
    gate = asyncio.Event()
    await relay.start_turn("conv-a", gen_from([sse({"n": 1}), END], gate, 0))
    await relay.start_turn("conv-b", gen_from([sse({"n": 2}), END], gate, 0))
    s = await Socket().connect()
    await s.attach("1", "conv-a")
    await s.attach("2", "conv-b")
    ta, tb = relay._turns["conv-a"], relay._turns["conv-b"]
    await s.until(lambda: len(ta.subscribers) == 1 and len(tb.subscribers) == 1)
    s.send({"op": "detach", "attach_id": "1"})
    await s.until(lambda: len(ta.subscribers) == 0)
    assert len(tb.subscribers) == 1 and not ta.done
    assert mux_mod.attached_conversations() == 1
    gate.set()
    await s.until(lambda: "2" in s.ended)
    assert "1" not in s.frames and "1" not in s.ended
    await s.leave()


@pytest.mark.asyncio
async def test_a_detach_sent_straight_after_its_attach_finds_the_pump():
    """Ops are handled in order: an attach still being answered cannot be
    overtaken by its detach and left subscribed with nobody reading."""
    gate = asyncio.Event()
    await relay.start_turn("conv-a", gen_from([sse({"n": 1}), END], gate, 0))
    s = await Socket().connect()
    s.send({"op": "attach", "attach_id": "1", "conversation_id": "conv-a"})
    s.send({"op": "detach", "attach_id": "1"})
    s.send({"op": "attach", "attach_id": "2", "conversation_id": "conv-a"})
    await s.until(lambda: "2" in s.replies)
    turn = relay._turns["conv-a"]
    await s.until(lambda: len(turn.subscribers) == 1)
    assert s.replies["1"]["status"] == 200                              # it did attach
    assert mux_mod.attached_conversations() == 1                        # and was detached
    gate.set()
    await s.until(lambda: "2" in s.ended)
    await s.leave()


@pytest.mark.asyncio
async def test_closing_the_socket_removes_every_subscription_and_the_mux():
    gate = asyncio.Event()
    await relay.start_turn("conv-a", gen_from([sse({"n": 1}), END], gate, 0))
    await relay.start_turn("conv-b", gen_from([sse({"n": 2}), END], gate, 0))
    s = await Socket().connect()
    await s.attach("1", "conv-a")
    await s.attach("2", "conv-b")
    turns = [relay._turns["conv-a"], relay._turns["conv-b"]]
    await s.until(lambda: all(len(t.subscribers) == 1 for t in turns))
    assert mux_mod.open_count() == 1
    await s.leave()
    assert all(len(t.subscribers) == 0 for t in turns)
    assert not any(t.done for t in turns)                               # the turns run on
    assert mux_mod.open_count() == 0 and mux_mod.attached_conversations() == 0
    gate.set()


@pytest.mark.asyncio
async def test_cancelling_the_handler_still_removes_its_subscriptions():
    """The server stopping (or Starlette's test client leaving) cancels the
    handler.  Cleanup is shielded; before it was, a cancel that landed in
    the cleanup ended it early."""
    gate = asyncio.Event()
    await relay.start_turn("conv-a", gen_from([sse({"n": 1}), END], gate, 0))
    s = await Socket().connect()
    await s.attach("1", "conv-a")
    turn = relay._turns["conv-a"]
    await s.until(lambda: len(turn.subscribers) == 1)
    s.task.cancel()
    await asyncio.gather(s.task, return_exceptions=True)
    await s.until(lambda: len(turn.subscribers) == 0 and mux_mod.open_count() == 0)
    assert not turn.done
    gate.set()


@pytest.mark.asyncio
async def test_a_message_that_is_not_json_ends_the_socket_cleanly():
    gate = asyncio.Event()
    await relay.start_turn("conv-a", gen_from([END], gate, 0))
    s = await Socket().connect()
    await s.attach("1", "conv-a")
    s.send(json.JSONDecodeError("bad", "x", 0))
    await asyncio.wait_for(s.task, 3.0)
    assert mux_mod.open_count() == 0
    assert len(relay._turns["conv-a"].subscribers) == 0
    gate.set()


@pytest.mark.asyncio
async def test_a_handoff_attach_takes_over_at_the_marker_with_no_replay():
    gate = asyncio.Event()
    frames = [sse({"i": i}) for i in range(6)] + [END]
    await relay.start_turn("conv-a", gen_from(frames, gate, 3))
    old: List[str] = []

    async def read_old():
        async for f in relay.subscribe("conv-a"):
            old.append(f)

    reader = asyncio.create_task(read_old())
    s = await Socket().connect()
    await s.until(lambda: len(old) == 3)
    assert (await s.attach("h", "conv-a", handoff="tok1"))["status"] == 200
    marker = relay.handoff_marker("tok1")
    await s.until(lambda: marker in old)
    gate.set()
    await s.until(lambda: "h" in s.ended)
    await reader
    at = old.index(marker)
    assert old[:at] + s.frames["h"] == frames                           # every frame once
    await s.leave()


@pytest.mark.asyncio
async def test_a_foreign_origin_is_refused_before_accept(monkeypatch):
    s = await Socket(origin="https://evil.example").connect()
    await asyncio.wait_for(s.task, 3.0)
    assert not s.accepted and s.closed_with == mux_mod.WS_CLOSE_ORIGIN
    assert mux_mod.open_count() == 0
    # The same handler accepts a loopback page (the path ran at all).
    ok = await Socket(origin="http://127.0.0.1:9112").connect()
    assert ok.accepted
    await ok.leave()


@pytest.mark.asyncio
async def test_the_cap_on_open_muxes_counts_both_transports(monkeypatch):
    monkeypatch.setattr(mux_mod, "MAX_MUXES", 1)
    first = await Socket().connect()
    assert first.accepted
    second = await Socket().connect()
    await asyncio.wait_for(second.task, 3.0)
    assert not second.accepted and second.closed_with == mux_mod.WS_CLOSE_FULL
    assert (await mux_mod.open_mux()).status_code == 429                # the SSE mux too
    await first.leave()
    assert (await mux_mod.open_mux()).status_code == 200


@pytest.mark.asyncio
async def test_the_socket_sends_keepalives_when_idle(monkeypatch):
    monkeypatch.setattr(mux_mod, "KEEPALIVE_SECONDS", 0.02)
    s = await Socket().connect()
    await s.until(lambda: s.keepalives >= 2)
    assert s.messages[0].startswith(": mux ")
    await s.leave()


def test_the_route_is_on_the_router_the_server_mounts():
    """Through Starlette: the path, the upgrade, the origin check and one
    answered op.  app/server.py includes this same router object."""
    relay._reset_for_tests()
    app = FastAPI()
    app.include_router(mux_mod.router)
    from tests.route_paths import route_paths
    assert mux_mod.WS_PATH in route_paths(app)
    import app.server as server_mod
    assert server_mod.chat_turn_mux_router is mux_mod.router
    assert mux_mod.WS_PATH in route_paths(server_mod.app)
    with TestClient(app) as client:
        with client.websocket_connect(mux_mod.WS_PATH, headers={"origin": "http://localhost:6969"}) as ws:
            assert ws.receive_text().startswith(": mux ")
            ws.send_json({"op": "attach", "attach_id": "1", "conversation_id": "nobody"})
            reply = json.loads(ws.receive_text()[len("data: "):])
            assert reply["re"] == "1" and reply["status"] == 404
        with pytest.raises(WebSocketDisconnect) as refused:
            with client.websocket_connect(mux_mod.WS_PATH, headers={"origin": "https://evil.example"}):
                pass
        assert refused.value.code == mux_mod.WS_CLOSE_ORIGIN
