"""A parked turn keeps its answer in the replay buffer, and folding a content
delta costs the size of the delta.

Two defects found on the 2026-12-04 stall hunt, both in
``chat_turn_relay._record``:

  * Every keepalive frame was recorded.  A turn that has answered and is
    waiting for Apply emits one every 15 s and nothing else.  After 19,700 of
    them (82 hours) the 20,000-frame buffer started dropping the answer; at
    21,000 a reload replayed heartbeats only, without the ``diff_wait`` frame.
  * Each content delta was folded by parsing and re-serializing the whole
    accumulated frame: 457 ms of event-loop time over a 61,500-character
    answer, growing with the square of its length.

Asserted end to end through ``start_turn`` and ``subscribe``: what a reload
receives.
"""
import asyncio
import json
import time
from typing import List

import pytest

import app.agents.chat_turn_relay as relay


def sse(payload) -> str:
    return f"data: {json.dumps(payload)}\n\n"


HEARTBEAT = sse({"heartbeat": True, "type": "heartbeat"})


@pytest.fixture(autouse=True)
def _clean_relay():
    relay._reset_for_tests()
    yield
    relay._reset_for_tests()


async def _reload(conversation_id: str, seconds: float = 0.3) -> List[str]:
    got: List[str] = []

    async def read():
        async for frame in relay.subscribe(conversation_id):
            got.append(frame)

    task = asyncio.create_task(read())
    await asyncio.sleep(seconds)
    task.cancel()
    try:
        await task
    except asyncio.CancelledError:
        pass
    return got


async def test_a_parked_turn_keeps_its_answer_through_any_number_of_heartbeats():
    gate = asyncio.Event()
    fed = asyncio.Event()
    heartbeats = relay._MAX_FRAMES + 2000      # past the point the answer used to be dropped

    async def source():
        for i in range(300):
            yield sse({"type": "thinking", "content": f"real-{i}"})
        yield sse({"type": "diff_wait", "state": "waiting", "segment_id": "s"})
        for i in range(heartbeats):
            yield HEARTBEAT
            if i % 500 == 0:
                await asyncio.sleep(0)
        fed.set()
        await gate.wait()                       # parked: nobody has clicked Apply

    await relay.start_turn("parked", source())
    await asyncio.wait_for(fed.wait(), 20)
    got = await _reload("parked")
    status = relay.status("parked")
    gate.set()

    assert sum(1 for f in got if '"real-' in f) == 300
    assert any('"diff_wait"' in f for f in got)
    assert status["dropped_frames"] == 0
    # The heartbeats were seen (the path ran) and are kept as one frame.
    assert got.count(HEARTBEAT) == 1
    assert status["buffered_frames"] == 302


async def test_heartbeats_between_other_frames_keep_their_place():
    turn = relay._Turn("order", None)
    frames = [sse({"content": "a"}), HEARTBEAT, HEARTBEAT, sse({"content": "b"}),
              HEARTBEAT, sse({"type": "tool_start"}), HEARTBEAT, HEARTBEAT, HEARTBEAT]
    for f in frames:
        relay._record(turn, f)
    # One heartbeat per run, and content is not folded across a heartbeat.
    assert list(turn.frames) == [sse({"content": "a"}), HEARTBEAT, sse({"content": "b"}),
                                 HEARTBEAT, sse({"type": "tool_start"}), HEARTBEAT]


# Text that exercises JSON escaping at the join: quotes, backslashes at the
# end of one delta, control characters, non-ASCII, and a surrogate pair
# split across two deltas.
_AWKWARD = ['plain ', 'ends with a backslash \\', '"quoted" start', '', 'tab\there\n',
            'caf\u00e9 \u2603 ', '\ud83d', '\ude00', ' {"content": "nested"} ', '\\"', 'end']


def test_folded_frame_equals_the_serialization_of_the_joined_text():
    turn = relay._Turn("fold", None)
    for piece in _AWKWARD:
        relay._record(turn, sse({"content": piece}))
    assert len(turn.frames) == 1
    assert turn.frames[0] == sse({"content": "".join(_AWKWARD)})
    assert turn.frame_bytes == len(turn.frames[0])


@pytest.mark.parametrize("other", [
    sse({"content": "x", "type": "text"}),      # a second key
    sse({"content": ["not", "text"]}),          # not a string
    sse({"type": "thinking", "content": "t"}),  # content is not the only key
    'data: {"content":"compact"}\n\n',          # another serialization
])
def test_frames_that_are_not_plain_content_are_never_folded(other):
    turn = relay._Turn("nofold", None)
    for f in (sse({"content": "a"}), other, sse({"content": "b"}), sse({"content": "c"})):
        relay._record(turn, f)
    assert list(turn.frames) == [sse({"content": "a"}), other, sse({"content": "bc"})]


def test_fold_cost_does_not_grow_with_the_text_already_folded():
    """The old fold re-parsed the accumulated frame: its per-delta cost at
    400,000 characters was about 70 times its cost at 5,000."""
    def per_delta(prefill: int) -> float:
        turn = relay._Turn("cost", None)
        relay._record(turn, sse({"content": "x" * prefill}))
        delta = sse({"content": "fourteen chars"})
        t0 = time.perf_counter()
        for _ in range(300):
            relay._record(turn, delta)
        elapsed = time.perf_counter() - t0
        assert len(turn.frames) == 1                # the fold path ran
        return elapsed / 300

    small, large = per_delta(5_000), per_delta(400_000)
    assert large < small * 25 + 0.0002, f"{small * 1e6:.1f} us at 5K, {large * 1e6:.1f} us at 400K"
