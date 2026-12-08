"""A credential failure in the middle of a turn, through the real loop.

Conversation 665627e5 (2026-12-07): the model call after a tool round
failed with expired credentials and the turn ended there.  The loop now
waits for the credential check to pass and repeats that model call
(tests/test_auth_wait_resume.py covers the wait by itself).

The harness is test_stream_loop_recovery_seam's: a scripted provider, a
stubbed tool boundary, everything between is the real executor.  Asserted
on what the model was SENT (one conversation per model call) and what the
user SAW (yielded events).
"""
import copy
import os
import sys
from unittest.mock import MagicMock, patch

import pytest

sys.path.insert(0, os.path.dirname(__file__))
import test_stream_loop_recovery_seam as s  # noqa: E402

from app.providers.base import ErrorEvent, ErrorType  # noqa: E402
from app.streaming_tool_executor import StreamingToolExecutor  # noqa: E402
from app.utils import chat_spawn  # noqa: E402
from app.utils import credential_preflight as cp  # noqa: E402
from app.utils.custom_exceptions import KnownCredentialException  # noqa: E402

CONV = "conv-auth-wait"
HELP = "AWS credentials have expired.\n\nRun 'mwinit' to refresh your Midway credentials."
EXPIRED = "ExpiredTokenException: The security token included in the request is expired"


class _Provider(s._ScriptedProvider):
    """A script entry that is an exception is raised; a list is yielded."""

    async def stream_response(self, conversation, system_content, tools, config):
        self.calls.append(copy.deepcopy(conversation))
        step = self.script[len(self.calls) - 1] if len(self.calls) <= len(self.script) else []
        if isinstance(step, BaseException):
            raise step
        for ev in step:
            yield ev


RAISED = KnownCredentialException(EXPIRED)
AS_EVENT = [ErrorEvent(message=EXPIRED, error_type=ErrorType.AUTH)]


@pytest.fixture(autouse=True)
def _fast(monkeypatch):
    chat_spawn._reset_for_tests()
    monkeypatch.setattr(StreamingToolExecutor, "AUTH_WAIT_POLL_SECONDS", 0.01)
    yield
    chat_spawn._reset_for_tests()


def _check(monkeypatch, answers):
    seen = []

    def probe(endpoint):
        seen.append(endpoint)
        return answers[min(len(seen), len(answers)) - 1]

    monkeypatch.setattr(cp, "credential_failure", probe)
    return seen


async def _run(script, **kw):
    provider = _Provider(script)
    ex = s._make_executor(provider)
    ex.endpoint = "bedrock"
    events = []
    mgr = MagicMock()
    mgr.is_initialized = True
    with patch("app.mcp.manager.get_mcp_manager", return_value=mgr), \
         patch("app.tool_execution.execute_single_tool", s._fake_execute_single_tool), \
         patch("app.streaming_tool_executor.StreamingToolExecutor._FEEDBACK_GRACE_SECONDS", 0, create=True):
        async for ev in ex.stream_with_tools(
                messages=[{"role": "user", "content": "Go"}], tools=[],
                conversation_id=CONV, **kw):
            events.append(ev)
            if len(events) > 400:
                break
    return provider, events


def _errors(events):
    return [e for e in events if e.get("type") == "error"]


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", [RAISED, AS_EVENT], ids=["raised", "error-event"])
async def test_the_turn_waits_and_finishes_once_the_credential_is_renewed(monkeypatch, failure):
    seen = _check(monkeypatch, [HELP, HELP, None])
    provider, events = await _run([s._tool_call("t1"), failure, s.FINAL])
    assert not _errors(events)
    text = s._final_text(events)
    assert "This turn is waiting" in text and "Credentials are valid again" in text
    assert text.rstrip().endswith("All done.")
    assert seen == ["bedrock"] * 3
    # The failed call was repeated with the same conversation: the tool
    # round before it was not redone.
    assert len(provider.calls) == 3
    assert provider.calls[2] == provider.calls[1]
    assert s._has_tool_result(s._last_user_turn(provider.calls[2]))
    assert len([e for e in events if e.get("type") == "tool_start"]) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", [RAISED, AS_EVENT], ids=["raised", "error-event"])
async def test_without_a_confirmed_bad_credential_the_error_is_shown_as_before(monkeypatch, failure):
    seen = _check(monkeypatch, [None])
    provider, events = await _run([s._tool_call("t1"), failure, s.FINAL])
    assert seen == ["bedrock"]                              # control: the loop asked
    assert len(provider.calls) == 2
    error, = _errors(events)
    assert error["error_type"] == "authentication_error" and error["can_retry"] is True
    assert "This turn is waiting" not in s._final_text(events)


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", [RAISED, AS_EVENT], ids=["raised", "error-event"])
async def test_a_first_model_call_that_fails_shows_the_error_at_once(monkeypatch, failure):
    seen = _check(monkeypatch, [HELP, None])
    provider, events = await _run([failure, s.FINAL])
    assert len(provider.calls) == 1 and seen == []
    error, = _errors(events)
    assert error["error_type"] == "authentication_error"


@pytest.mark.asyncio
@pytest.mark.parametrize("kw", [{"unattended": True}, {"is_delegate": True}],
                         ids=["task-run", "delegate"])
async def test_unattended_turns_end_on_the_error_as_before(monkeypatch, kw):
    seen = _check(monkeypatch, [HELP, None])
    provider, events = await _run([s._tool_call("t1"), RAISED, s.FINAL], **kw)
    assert len(provider.calls) == 2 and seen == []
    assert [e["error_type"] for e in _errors(events)] == ["authentication_error"]


@pytest.mark.asyncio
async def test_repeated_failures_stop_waiting_after_the_allowance(monkeypatch):
    # The check says "valid" after each wait but the endpoint keeps refusing.
    _check(monkeypatch, [HELP, None, HELP, None, HELP, None, HELP, None])
    cap = StreamingToolExecutor.AUTH_WAIT_MAX_CONSECUTIVE
    provider, events = await _run([s._tool_call("t1")] + [RAISED] * (cap + 3))
    assert len(provider.calls) == 1 + cap + 1               # tool round, cap waits, one last try
    assert s._final_text(events).count("This turn is waiting") == cap
    assert [e["error_type"] for e in _errors(events)] == ["authentication_error"]
