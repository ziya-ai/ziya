"""A turn that loses its credential mid-work waits and resumes.

Conversation 665627e5 (2026-12-07): credentials expired at iteration 11.
The executor ended the turn, and Retry would have started it over.  A turn
a person sent that has done work now waits for the credential check to
pass and repeats the failed model call.

Seams: who waits (``_auth_wait_applies``), the wait itself
(``_hold_for_credentials``, against the real credential_preflight entry
point), and both places the loop meets an auth failure.
"""
import inspect
import os
import sys

import pytest

sys.path.insert(0, os.path.dirname(__file__))
import test_await_diff_apply as h  # noqa: E402

from app.streaming_tool_executor import StreamingToolExecutor  # noqa: E402
from app.utils import chat_spawn  # noqa: E402
from app.utils import credential_preflight as cp  # noqa: E402

HELP = "AWS credentials have expired.\n\nRun 'mwinit' to refresh your Midway credentials and try again.\n\nMore."
DECISION = StreamingToolExecutor._AUTH_WAIT_DECISION


@pytest.fixture
def ex(monkeypatch):
    monkeypatch.setattr(StreamingToolExecutor, "AUTH_WAIT_POLL_SECONDS", 0.01)
    executor = h._make_executor(h._Provider([]))
    executor.endpoint = "bedrock"
    executor._background_turn = False
    return executor


def _probes(monkeypatch, answers):
    """credential_failure answers these in turn, then the last one."""
    seen = []

    def probe(endpoint):
        seen.append(endpoint)
        return answers[min(len(seen), len(answers)) - 1]

    monkeypatch.setattr(cp, "credential_failure", probe)
    return seen


async def _hold(ex, state, cancel=lambda: False):
    events = [ev async for ev in ex._hold_for_credentials(11, state, cancel)]
    decision = events.pop()
    assert decision["type"] == DECISION
    assert not [e for e in events if e.get("type") == DECISION]
    return events, decision["resume"]


def _text(events):
    return "".join(e.get("content", "") for e in events if e.get("type") == "text")


@pytest.mark.asyncio
async def test_the_turn_waits_then_resumes_when_the_credential_is_renewed(ex, monkeypatch):
    seen = _probes(monkeypatch, [HELP, HELP, HELP, None])
    state = {}
    events, resume = await _hold(ex, state)
    assert resume is True
    assert seen == ["bedrock"] * 4                       # checked until it passed
    text = _text(events)
    assert "AWS credentials have expired. Run 'mwinit'" in text
    assert "waiting" in text and text.rstrip().endswith("continuing.*")
    assert len([e for e in events if e.get("type") == "heartbeat"]) == 3
    assert state["auth_waits"] == 1


@pytest.mark.asyncio
async def test_no_wait_unless_the_check_confirms_the_credential_is_bad(ex, monkeypatch):
    seen = _probes(monkeypatch, [None])
    state = {}
    events, resume = await _hold(ex, state)
    assert seen == ["bedrock"]                            # control: it was asked
    assert (events, resume, state) == ([], False, {})


@pytest.mark.asyncio
async def test_stop_or_a_sent_message_ends_the_wait_without_resuming(ex, monkeypatch):
    seen = _probes(monkeypatch, [HELP])
    polls = []
    events, resume = await _hold(ex, {}, cancel=lambda: polls.append(1) or len(polls) > 2)
    assert resume is False
    assert "waiting" in _text(events) and "continuing" not in _text(events)
    assert len(seen) <= 2


@pytest.mark.asyncio
async def test_the_wait_gives_up_at_its_limit(ex, monkeypatch):
    monkeypatch.setattr(StreamingToolExecutor, "AUTH_WAIT_MAX_SECONDS", 0.05)
    seen = _probes(monkeypatch, [HELP])
    events, resume = await _hold(ex, {})
    assert resume is False and len(seen) >= 2            # control: it did poll
    assert "continuing" not in _text(events)


@pytest.mark.asyncio
async def test_a_check_that_raises_is_not_a_reason_to_wait(ex, monkeypatch):
    def boom(endpoint):
        raise RuntimeError("no plugins")
    monkeypatch.setattr(cp, "credential_failure", boom)
    assert await _hold(ex, {}) == ([], False)


def test_only_a_persons_turn_that_has_done_work_waits(ex):
    chat_spawn._reset_for_tests()
    kw = dict(unattended=False, is_delegate=False, throttle_state={})
    assert ex._auth_wait_applies("c1", 11, **kw) is True
    assert ex._auth_wait_applies("c1", 0, **kw) is False          # first call: show the error
    assert ex._auth_wait_applies(None, 11, **kw) is False
    assert ex._auth_wait_applies("c1", 11, **{**kw, "unattended": True}) is False
    assert ex._auth_wait_applies("c1", 11, **{**kw, "is_delegate": True}) is False
    at_cap = {"auth_waits": StreamingToolExecutor.AUTH_WAIT_MAX_CONSECUTIVE}
    assert ex._auth_wait_applies("c1", 11, **{**kw, "throttle_state": at_cap}) is False
    ex._background_turn = True
    assert ex._auth_wait_applies("c1", 11, **kw) is False
    ex._background_turn = False
    try:
        chat_spawn.note_turn_files("c1", [], server_started=True)
        assert ex._auth_wait_applies("c1", 11, **kw) is False      # the supervisor restarts it
        assert ex._auth_wait_applies("c2", 11, **kw) is True
    finally:
        chat_spawn._reset_for_tests()


def test_both_places_the_loop_meets_an_auth_failure_use_the_wait():
    src = inspect.getsource(StreamingToolExecutor._stream_with_tools_impl)
    assert src.count("self._hold_for_credentials(") == 2
    assert src.count("self._auth_wait_applies(") == 2
    # A provider ErrorEvent: resumed through the re-send path, before the
    # error chunk is built.
    event = src[src.index("if stream_event.error_type == ErrorType.AUTH:"):]
    event = event[:event.index("_install_msg = missing_install_message")]
    assert event.index("self._hold_for_credentials(") < event.index("'error': 'authentication_error'")
    resumed = event[event.index("if _auth_resumed:"):event.index("from app.plugins import")]
    assert "non_retryable_error_surfaced = False" in resumed
    assert "thinking_signature_retry_pending = True" in resumed
    # A raised error: resumed by repeating the iteration, before the chunk.
    raised = src[src.index("# Non-retryable: yield error chunk and return"):]
    raised = raised[:raised.index("yield error_info['error_chunk']")]
    assert "error_info['type'] == 'auth' and self._auth_wait_applies(" in raised
    assert "continue  # Repeat the same iteration" in raised
    # A completed model call gives later failures a fresh allowance.
    assert "throttle_state['auth_waits'] = 0" in src
