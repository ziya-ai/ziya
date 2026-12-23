"""The priority gate in the model loop (StreamingToolExecutor.stream_with_tools).

While another conversation has priority (app/utils/priority_hold.py) a turn
makes no model call: it waits at the top of the iteration loop.  What is
already in flight is not cut off, so a hold claimed in the middle of a turn
takes effect at that turn's NEXT model call.

The harness is test_stream_loop_recovery_seam's: a scripted provider, a
stubbed tool boundary, everything between is the real executor.  Asserted
on how many model calls the provider received and on what the turn yielded.
"""
import asyncio
import os
import sys
import uuid
from unittest.mock import MagicMock, patch

import pytest

sys.path.insert(0, os.path.dirname(__file__))
import test_stream_loop_recovery_seam as s  # noqa: E402

from app.utils import chat_spawn  # noqa: E402
from app.utils import priority_hold as ph  # noqa: E402

OWNER = "conv-owner"
HELD = {"type": "processing_state", "state": "held_for_priority"}
RESUMED = {"type": "processing_state", "state": "awaiting_model_response"}
# The first tool round in a process is slow (the tool layer loads); the
# bound is only there so a turn that never ends fails instead of hanging.
WAIT = 45.0


@pytest.fixture(autouse=True)
def _clean(monkeypatch):
    ph._reset_for_tests()
    chat_spawn._reset_for_tests()
    monkeypatch.setattr(ph, "POLL_SECONDS", 0.01)
    yield
    ph._reset_for_tests()
    chat_spawn._reset_for_tests()


def _conv() -> str:
    """A conversation of its own for each turn, so nothing one test leaves
    under a conversation id reaches the next."""
    return f"conv-held-{uuid.uuid4().hex[:8]}"


class _Turn:
    """One turn through the real loop, run as a task so the test can act
    while it is held."""

    def __init__(self, script, execute=s._fake_execute_single_tool, conv=None):
        self.conv = conv or _conv()
        self.provider = s._ScriptedProvider(script)
        self.events = []
        self._execute = execute
        self.task = asyncio.ensure_future(self._run())

    async def _run(self):
        ex = s._make_executor(self.provider)
        mgr = MagicMock()
        mgr.is_initialized = True
        # app.tool_batch binds execute_single_tool when it is first imported,
        # so the name is replaced there as well.  Replaced in
        # app.tool_execution alone, the first test of a process to run a
        # tool decided which stand-in every later test got.
        with patch("app.mcp.manager.get_mcp_manager", return_value=mgr), \
             patch("app.tool_execution.execute_single_tool", self._execute), \
             patch("app.tool_batch.execute_single_tool", self._execute), \
             patch("app.streaming_tool_executor.StreamingToolExecutor._FEEDBACK_GRACE_SECONDS",
                   0, create=True):
            async for ev in ex.stream_with_tools(
                    messages=[{"role": "user", "content": "Go"}], tools=[],
                    conversation_id=self.conv):
                self.events.append(ev)
                if len(self.events) > 400:
                    break

    def held(self):
        return HELD in self.events

    def seen(self):
        return [e.get("state") or e.get("type") for e in self.events]

    async def finish(self):
        await asyncio.wait_for(self.task, WAIT)

    async def held_or_done(self):
        """Wait for the turn to reach the gate.  A loop with no gate runs
        to its end instead, so the assertion that follows fails; it does
        not hang."""
        loop = asyncio.get_event_loop()
        end = loop.time() + WAIT
        while not (self.held() or self.task.done()):
            assert loop.time() < end, "the turn neither reached the gate nor ended"
            await asyncio.sleep(0.005)


async def test_a_held_turn_makes_no_model_call_until_the_hold_is_released():
    ph.claim(OWNER)
    turn = _Turn([s.FINAL])
    await turn.held_or_done()
    assert turn.held(), ("the turn made its model call while another conversation had "
                         f"priority: {turn.seen()}")
    await asyncio.sleep(0.05)
    assert turn.provider.calls == [] and not turn.task.done()
    assert ph.status()["waiting"] == [turn.conv]
    ph.release()
    await turn.finish()
    assert len(turn.provider.calls) == 1
    assert s._final_text(turn.events).rstrip().endswith("All done.")
    assert turn.events.index(HELD) < turn.events.index(RESUMED)


async def test_the_turn_of_the_conversation_that_has_priority_is_not_held():
    conv = _conv()
    ph.claim(conv)
    turn = _Turn([s._tool_call("t1"), s.FINAL], conv=conv)
    await turn.finish()
    assert not turn.held()
    assert len(turn.provider.calls) == 2
    assert s._final_text(turn.events).rstrip().endswith("All done.")


async def test_a_hold_claimed_mid_turn_takes_effect_at_the_next_model_call():
    claimed = []

    async def claiming_tool(ctx):
        ph.claim(OWNER)                      # someone takes priority while this tool runs
        claimed.append(ctx.tool_id)
        async for ev in s._fake_execute_single_tool(ctx):
            yield ev

    turn = _Turn([s._tool_call("t1"), s.FINAL], execute=claiming_tool)
    await turn.held_or_done()
    assert claimed, f"the tool never ran, so nothing claimed the hold: {turn.seen()}"
    assert turn.held(), f"the turn went on to its next model call under a hold: {turn.seen()}"
    # The model call and the tool that were in flight were not cut off.
    assert len(turn.provider.calls) == 1
    assert [e for e in turn.events if e.get("type") == "tool_start"]
    ph.release()
    await turn.finish()
    assert len(turn.provider.calls) == 2
    # Nothing was lost: the second call carries the tool's result.
    assert s._has_tool_result(s._last_user_turn(turn.provider.calls[1]))
    assert s._final_text(turn.events).rstrip().endswith("All done.")


async def test_a_held_turn_can_be_stopped():
    ph.claim(OWNER)
    turn = _Turn([s.FINAL])
    await turn.held_or_done()
    assert turn.held(), f"the turn was not held: {turn.seen()}"
    turn.task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await turn.task
    assert turn.provider.calls == []
    assert ph.status()["waiting"] == [] and ph.should_wait(turn.conv)
