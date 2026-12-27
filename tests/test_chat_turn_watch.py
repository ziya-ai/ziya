"""A browser follows a running server-started turn without subscribing to it
(``chat_turn_relay.note_watched``, POST /api/chat/turns/watch).

Death report of 2026-12-26: a tab attached to 93 running turns, nearly all
started by the server, reached 3.6 GB of JS heap and died.  The browser now
attaches only to the turn on screen and posts a watch for the rest, so
``has_viewer`` (the diff-apply hold, the context recovery card) answers as
it did when the tab was attached.
"""
import asyncio
from pathlib import Path

import app.agents.chat_turn_relay as relay
from tests.test_server_turn import (  # noqa: F401 -- env is a fixture
    DONE, env, text, wait_done,
)
from tests.test_server_turn_parity import _start

ROOT = Path(__file__).resolve().parents[1]


async def test_a_watched_server_turn_has_a_viewer_until_the_watch_lapses(env):
    _src, dst = env
    gate = asyncio.Event()
    await _start(dst, [text("a"), text("b"), DONE], gate=gate, gate_after=1)
    assert relay.has_viewer(dst) is False                 # control: nobody follows it
    assert relay.note_watched([dst], ttl=0.15) == 1
    assert relay.has_viewer(dst) is True
    assert relay.status(dst)["subscribers"] == 0          # watched, not subscribed
    await asyncio.sleep(0.25)
    assert relay.has_viewer(dst) is False                 # lapsed
    assert relay.note_watched([dst]) == 1                 # renewed by the next poll
    assert relay.has_viewer(dst) is True
    gate.set()
    await wait_done(dst)


async def test_only_running_server_turns_are_noted(env):
    _src, dst = env
    gate = asyncio.Event()
    await _start(dst, [text("a"), DONE], gate=gate, gate_after=1)

    async def plain():
        yield 'data: {"content": "x"}\n\n'
        await asyncio.sleep(5)
    await relay.start_turn("browser-turn", plain())
    try:
        assert relay.note_watched(["unknown", "browser-turn", 7, None, dst]) == 1
        assert relay.note_watched("not a list") == 0
        assert relay.note_watched(None) == 0
        assert set(relay._watched) == {dst}
    finally:
        await relay.cancel_turn("browser-turn")
    gate.set()
    await wait_done(dst)
    # A finished turn is not noted, and lapsed entries are dropped.
    assert relay.note_watched([dst]) == 0
    relay._watched[dst] = 0.0
    relay.note_watched([])
    assert relay._watched == {}


def test_the_endpoint_is_mounted_and_calls_the_relay():
    src = (ROOT / "app" / "server.py").read_text()
    at = src.index("@app.post('/api/chat/turns/watch')")
    body = src[at:src.index("@app.", at + 10)]
    assert "chat_turn_relay.note_watched(" in body and "conversation_ids" in body
