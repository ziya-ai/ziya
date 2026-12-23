"""The conversation on screen is written to the mux socket before other turns.

Reported 2026-12-21: on a loaded server, a conversation took up to minutes
to show after it was selected, while the UI stayed responsive.  With a
WebSocket mux the tab streams every running turn over one socket, the one
on screen included (chat_turn_mux module docstring), and the reload sweep
and the server-turn poll attach every running turn with a full replay.
All of their frames went through one first-come queue, so the selected
turn's replay was written interleaved with every other turn's, and the
answer to its attach waited behind a full queue too (``_ws_op`` awaited
``queue.put``).

What must hold:
  * frames of the viewed conversation go out ahead of background frames,
    and the attach answer does not wait behind them;
  * each turn's frames still arrive complete and in order, also when the
    view moves to a turn mid-stream;
  * background turns share what is left in turn, so a short one is not
    stuck behind a long replay.
"""
import asyncio
import os
import sys
from typing import List

import pytest

sys.path.insert(0, os.path.dirname(__file__))
from test_chat_turn_mux_ws import END, Socket, direct, gen_from, sse  # noqa: E402

import app.agents.chat_turn_mux as mux_mod
import app.agents.chat_turn_relay as relay


class OrderedSocket(Socket):
    """Records the attach id of every frame, in the order written."""

    def __init__(self):
        super().__init__()
        self.order: List[str] = []

    async def send_text(self, text: str):
        await super().send_text(text)
        import json
        for frame in text.split("\n\n")[:-1]:
            if frame.startswith("data: "):
                env = json.loads(frame[6:])
                self.order.append("re:" + env["re"] if "re" in env else env["a"])
        # A real socket write yields to the loop.
        await asyncio.sleep(0)


@pytest.fixture(autouse=True)
def _clean():
    relay._reset_for_tests()
    mux_mod._reset_for_tests()
    yield
    relay._reset_for_tests()
    mux_mod._reset_for_tests()


async def _endless(stop: asyncio.Event, tag: str):
    i = 0
    while not stop.is_set():
        yield sse({"bg": tag, "i": i})
        i += 1
        await asyncio.sleep(0)
    yield END


@pytest.mark.asyncio
async def test_the_viewed_turn_and_its_attach_answer_go_ahead_of_busy_background_turns():
    stop = asyncio.Event()
    for n in range(12):
        await relay.start_turn(f"bg-{n}", _endless(stop, str(n)), server_authored=True)
    gate = asyncio.Event()
    history = [sse({"v": i}) for i in range(600)]
    await relay.start_turn("viewed", gen_from(history + [END], gate, len(history)))
    await asyncio.sleep(0.05)                                   # the replay is buffered
    s = await OrderedSocket().connect()
    try:
        for n in range(12):
            assert (await s.attach(f"b{n}", f"bg-{n}"))["status"] == 200
        await s.until(lambda: len(s.order) > 2000)              # the background is busy
        s.send({"op": "view", "conversation_id": "viewed"})
        mark = len(s.order)
        s.send({"op": "attach", "attach_id": "v", "conversation_id": "viewed"})
        await s.until(lambda: len(s.frames.get("v", [])) == len(history), timeout=10)
        after = s.order[mark:]
        answered = after.index("re:v")
        last_v = len(after) - 1 - after[::-1].index("v")
        background_before_answer = sum(1 for a in after[:answered] if a.startswith("b"))
        background_during_replay = sum(1 for a in after[answered:last_v] if a.startswith("b"))
        # Positive control: the background kept streaming the whole time.
        assert sum(1 for a in s.order if a.startswith("b")) > 2000
        assert background_before_answer <= mux_mod.COALESCE_FRAMES, background_before_answer
        assert background_during_replay <= mux_mod.COALESCE_FRAMES, background_during_replay
        assert s.frames["v"] == history
    finally:
        stop.set()
        gate.set()
        await s.leave()


@pytest.mark.asyncio
async def test_frames_stay_complete_and_in_order_when_the_view_moves_mid_stream():
    gate_a, gate_b = asyncio.Event(), asyncio.Event()
    a = [sse({"a": i}) for i in range(300)] + [END]
    b = [sse({"b": i}) for i in range(300)] + [END]
    await relay.start_turn("conv-a", gen_from(a, gate_a, 150))
    await relay.start_turn("conv-b", gen_from(b, gate_b, 150))
    await asyncio.sleep(0.02)
    da, db = asyncio.create_task(direct("conv-a")), asyncio.create_task(direct("conv-b"))
    s = await OrderedSocket().connect()
    s.send({"op": "view", "conversation_id": "conv-b"})
    await s.attach("1", "conv-a")
    await s.attach("2", "conv-b")
    await s.until(lambda: len(s.frames.get("1", [])) >= 100 or len(s.frames.get("2", [])) >= 150)
    s.send({"op": "view", "conversation_id": "conv-a"})
    gate_a.set()
    s.send({"op": "view", "conversation_id": "conv-b"})
    gate_b.set()
    await s.until(lambda: {"1", "2"} <= set(s.ended), timeout=10)
    assert s.frames["1"] == await da == a
    assert s.frames["2"] == await db == b
    await s.leave()


@pytest.mark.asyncio
async def test_background_turns_take_turns():
    long = [sse({"long": i}) for i in range(2000)] + [END]
    short = [sse({"short": i}) for i in range(10)] + [END]
    await relay.start_turn("long", gen_from(long))
    await relay.start_turn("short", gen_from(short))
    await asyncio.sleep(0.05)
    s = await OrderedSocket().connect()
    await s.attach("L", "long")
    await s.until(lambda: len(s.frames.get("L", [])) > 100)
    mark = len(s.order)
    s.send({"op": "attach", "attach_id": "S", "conversation_id": "short"})
    await s.until(lambda: {"L", "S"} <= set(s.ended), timeout=10)
    after = s.order[mark:]
    last_s = len(after) - 1 - after[::-1].index("S")
    long_while_short_ran = sum(1 for a in after[:last_s] if a == "L")
    # Positive control: the long replay was still going when S attached.
    assert after.count("L") > 500
    # Round robin: about one L per S frame, plus at most one chunk in flight.
    assert long_while_short_ran <= len(short) + mux_mod.COALESCE_FRAMES, long_while_short_ran
    assert s.frames["L"] == long and s.frames["S"] == short
    await s.leave()
