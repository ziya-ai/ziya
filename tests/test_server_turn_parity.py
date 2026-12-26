"""A server-started turn must behave like a browser-started one
(design/model-spawned-subthreads.md, "Server-started turns must behave like
browser-started ones").  Server half:

  * the relay lists running turns cheaply (the browser's running marker and
    attach read it) and says whether a server-authored turn has a viewer
    (the diff-apply hold asks);
  * the turn's headers carry the id of the message the server is saving, and
    a browser that saves its own copy under that id leaves ONE message on
    the record with the server's content;
  * the diff-apply hold is requested only if the executor ends it for an
    unwatched turn, and the executor asks the relay.
"""
import asyncio
import re

import pytest
from pathlib import Path

import app.agents.chat_turn_relay as relay
from app.utils import server_turn as st
from app.utils.chat_message_ops import merge_messages

from tests.test_server_turn import (  # noqa: F401 -- env is a fixture
    B, DONE, _answer, _disk, env, factory, resolve, text, wait_done, wait_for,
)


ROOT = Path(__file__).resolve().parents[1]


async def _start(dst, frames, **fkw):
    raw = _disk(B, dst)
    raw["messages"].append({"id": "h2", "role": "human", "content": "go", "timestamp": 9})
    from tests.test_server_turn import _write
    _write(B, dst, raw)
    return await st.start_server_turn(
        dst, {"kind": "test"}, stream_factory=factory(frames, {}, **fkw), resolve_model=resolve)


# ── relay: what is running, and is anyone watching ────────────────────────

async def test_active_statuses_lists_running_turns_only(env):
    _src, dst = env
    assert relay.active_statuses() == []
    gate = asyncio.Event()
    turn_id = await _start(dst, [text("a"), text("b"), DONE], gate=gate, gate_after=1)
    got = relay.active_statuses()
    assert [(s["conversation_id"], s["turn_id"], s["server_authored"]) for s in got] == [
        (dst, turn_id, True)]
    gate.set()
    await wait_done(dst)
    assert relay.active_statuses() == []
    # The finished turn is still known to the general listing.
    assert any(s["conversation_id"] == dst for s in relay.all_statuses())


async def test_has_viewer_follows_subscribers_of_a_server_turn(env):
    _src, dst = env
    gate = asyncio.Event()
    await _start(dst, [text("a"), text("b"), DONE], gate=gate, gate_after=1)
    assert relay.has_viewer(dst) is False
    agen = relay.subscribe(dst)
    await agen.__anext__()
    assert relay.has_viewer(dst) is True
    await agen.aclose()
    assert relay.has_viewer(dst) is False
    gate.set()
    await wait_done(dst)
    assert relay.has_viewer(dst) is True          # nothing running: not "unwatched"


async def test_a_browser_started_turn_always_counts_as_viewed():
    relay._reset_for_tests()
    gate = asyncio.Event()

    async def plain():
        yield text("a")
        await gate.wait()
    await relay.start_turn("plain", plain())
    try:
        assert relay.has_viewer("plain") is True
        assert relay.has_viewer(None) is True and relay.has_viewer("unknown") is True
    finally:
        gate.set()
        await wait_done("plain")
        relay._reset_for_tests()


# ── one message, whoever saves ────────────────────────────────────────────

async def test_headers_name_the_message_the_server_saves(env):
    _src, dst = env
    gate = asyncio.Event()
    await _start(dst, [text("hello "), text("world"), DONE], gate=gate, gate_after=1)
    mid = relay.headers_for(dst).get(st.SERVER_MESSAGE_ID_HEADER)
    assert mid
    gate.set()
    await wait_done(dst)
    await wait_for(lambda: _answer(dst))
    saved = _answer(dst)
    assert [m["id"] for m in saved] == [mid]
    assert saved[0]["content"] == "hello world"


async def test_a_browser_copy_under_that_id_does_not_make_a_second_message(env):
    _src, dst = env
    await _start(dst, [text("server text"), DONE])
    await wait_done(dst)
    await wait_for(lambda: _answer(dst))
    raw = _disk(B, dst)
    mid = _answer(dst)[0]["id"]
    # What an attached browser pushes at stream end: the same turn, its own
    # rendering of it, stamped with the server's id.
    pushed = [dict(m) for m in raw["messages"][:-1]] + [
        {"id": mid, "role": "assistant", "content": "browser rendering", "timestamp": 1}]
    merged, _differs = merge_messages(raw["messages"], pushed, raw)
    assistants = [m for m in merged if m.get("id") == mid]
    assert len(merged) == len(raw["messages"]) and len(assistants) == 1
    assert assistants[0]["content"] == "server text"
    # Control: without the shared id the same push adds a second answer.
    pushed[-1] = {**pushed[-1], "id": "browser-own-id"}
    merged, _ = merge_messages(raw["messages"], pushed, raw)
    assert len(merged) == len(raw["messages"]) + 1


# ── diff-apply hold ───────────────────────────────────────────────────────

def test_hold_is_requested_only_when_the_executor_gates_it_on_a_viewer(monkeypatch):
    from app.streaming_tool_executor import StreamingToolExecutor
    monkeypatch.setattr(StreamingToolExecutor, "DIFF_HOLD_NEEDS_VIEWER", True, raising=False)
    assert st.viewer_gated_hold() is True
    monkeypatch.delattr(StreamingToolExecutor, "DIFF_HOLD_NEEDS_VIEWER", raising=False)
    assert st.viewer_gated_hold() is False


@pytest.mark.parametrize("watched", [True, False])
def test_the_hold_needs_a_viewer(watched):
    """The flag server_turn reads, and the loop's side of it run: a turn
    nobody is watching does not wait for its diffs to be applied."""
    import asyncio
    from unittest.mock import patch
    from app.streaming_tool_executor import StreamingToolExecutor
    from app.utils import apply_ledger as al
    from tests.test_await_diff_apply import CONV, _diffs_then_end, _final, _ok, _run, _until_waiting
    assert StreamingToolExecutor.DIFF_HOLD_NEEDS_VIEWER is True

    async def user(provider):
        if watched:
            await _until_waiting(provider)
            al.record(CONV, "app/x.py", _ok())
            al.record(CONV, "tests/test_x.py", _ok(("1",)))

    async def go():
        al.reset_for_tests()
        try:
            with patch("app.agents.chat_turn_relay.has_viewer", lambda cid: watched):
                return await _run([_diffs_then_end(), _final()], user, hold_for_diff_apply=True)
        finally:
            al.reset_for_tests()
    provider, events = asyncio.run(go())
    waits = [e for e in events if e.get("type") == "diff_wait"]
    if watched:                                         # control: the hold ran and resumed
        assert waits and waits[-1]["state"] == "done" and len(provider.calls) == 2
    else:
        assert waits == [] and len(provider.calls) == 1


def test_server_exposes_the_running_turns():
    src = (ROOT / "app" / "server.py").read_text()
    assert "@app.get('/api/chat/turns/active')" in src
    assert "chat_turn_relay.active_statuses()" in src
