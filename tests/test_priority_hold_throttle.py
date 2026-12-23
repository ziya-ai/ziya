"""A rate limit does not end the turn of the conversation that has priority.

A ``ThrottlingException`` ends a turn: the model loop retries read timeouts
and transient faults by itself, but a rate limit is shown with a Retry
button.  For the conversation that has priority
(app/utils/priority_hold.py) every other turn is waiting, so the quota
window refills for it alone; it retries every ``THROTTLE_RETRY_DELAY``
seconds for up to ``THROTTLE_RETRY_SECONDS``, then gives up as before.

Through the real loop (test_stream_loop_recovery_seam's harness).  Asserted
on how many model calls were made and on what the turn yielded.
"""
import asyncio
import os
import sys
import uuid
from unittest.mock import MagicMock, patch

import pytest

sys.path.insert(0, os.path.dirname(__file__))
import test_stream_loop_recovery_seam as s  # noqa: E402

from app.providers.base import ErrorEvent, ErrorType  # noqa: E402
from app.utils import chat_spawn  # noqa: E402
from app.utils import priority_hold as ph  # noqa: E402

THROTTLED = [ErrorEvent(message="ThrottlingException: Too many requests, please wait",
                        error_type=ErrorType.THROTTLE, retryable=True)]
WAIT = 45.0


@pytest.fixture(autouse=True)
def _clean(monkeypatch):
    ph._reset_for_tests()
    chat_spawn._reset_for_tests()
    monkeypatch.setattr(ph, "THROTTLE_RETRY_DELAY", 0.01)
    yield
    ph._reset_for_tests()
    chat_spawn._reset_for_tests()


async def _run(script, conv):
    provider = s._ScriptedProvider(script)
    ex = s._make_executor(provider)
    events = []
    mgr = MagicMock()
    mgr.is_initialized = True

    async def go():
        with patch("app.mcp.manager.get_mcp_manager", return_value=mgr), \
             patch("app.tool_execution.execute_single_tool", s._fake_execute_single_tool), \
             patch("app.tool_batch.execute_single_tool", s._fake_execute_single_tool), \
             patch("app.streaming_tool_executor.StreamingToolExecutor._FEEDBACK_GRACE_SECONDS",
                   0, create=True):
            async for ev in ex.stream_with_tools(
                    messages=[{"role": "user", "content": "Go"}], tools=[],
                    conversation_id=conv):
                events.append(ev)
                if len(events) > 400:
                    break

    await asyncio.wait_for(go(), WAIT)
    return provider, events


def _rate_limit_errors(events):
    return [e for e in events if e.get("type") == "throttling_error"]


def _conv():
    return f"conv-throttle-{uuid.uuid4().hex[:8]}"


async def test_the_priority_turn_retries_a_rate_limit_and_finishes():
    conv = _conv()
    ph.claim(conv)
    provider, events = await _run([THROTTLED, THROTTLED, s.FINAL], conv)
    assert not _rate_limit_errors(events), "the priority turn ended on a rate limit"
    assert len(provider.calls) == 3          # two refused, then the answer
    assert s._final_text(events).rstrip().endswith("All done.")
    # The same request each time: nothing was dropped or shortened.
    assert provider.calls[0] == provider.calls[1] == provider.calls[2]


async def test_without_priority_a_rate_limit_still_ends_the_turn():
    """Positive control: the retry is the priority conversation's alone."""
    provider, events = await _run([THROTTLED, s.FINAL], _conv())
    assert len(_rate_limit_errors(events)) == 1
    assert len(provider.calls) == 1


async def test_a_turn_held_by_someone_else_gets_no_retry_of_its_own():
    """A hold exists, but this turn is not the owner's: when the hold is
    released and its call is refused, it ends as it always did."""
    conv = _conv()
    ph.claim("conv-owner")
    asyncio.get_event_loop().call_later(0.3, ph.release)
    provider, events = await _run([THROTTLED, s.FINAL], conv)
    assert len(_rate_limit_errors(events)) == 1
    assert len(provider.calls) == 1


async def test_the_priority_retry_is_bounded(monkeypatch):
    conv = _conv()
    ph.claim(conv)
    monkeypatch.setattr(ph, "THROTTLE_RETRY_SECONDS", 0.0)
    provider, events = await _run([THROTTLED, s.FINAL], conv)
    assert len(_rate_limit_errors(events)) == 1
    assert len(provider.calls) == 1
