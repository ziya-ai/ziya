"""A background drafting turn's refusals must reach the client TAGGED.

The handoff drawer's draft request (``/api/chat`` with ``background: true``)
is neither recovered in place nor held for the recovery card: a prompt the
provider refuses as larger than the window ends the turn, and the client's
only right move is to fall back to a drafter conversation
(app/utils/handoff_drafter.py).  Until 2026-12-01 that refusal reached the
client as ``build_provider_error_chunk(message)`` -- no ``error`` key, so
``server.py`` relayed ``error_type: 'unknown'`` -- and the client classified
on the provider's TEXT with a regex that accepted two of the nine phrasings
the server does.  Both refusal paths (an ErrorEvent, and a provider that
raises) now yield ``build_context_limit_chunk``.

Second seam, same client: a call the consent gate refuses (a ``headless``
background turn refuses every ask-mode tool) yielded only the private
``_tool_result``.  The server forwards ``tool_display`` as the client's
``tool_result`` frame, so ``describeNoDraft`` read a refused ``handoff_write``
as "the model did not call handoff_write".  The refusal now yields a
``tool_display`` too.

Both FAIL until the diffs to app/streaming_tool_executor.py and
app/tool_execution.py are applied.
"""
import asyncio
import os
import sys

import pytest

sys.path.insert(0, os.path.dirname(__file__))
import test_await_diff_apply as h  # noqa: E402
import test_background_turn_tool_access as bg  # noqa: E402

from app.providers.base import ErrorEvent, ErrorType, StreamEnd, TextDelta  # noqa: E402
from app.utils.provider_error_chunks import CONTEXT_SIZE_ERROR, build_context_limit_chunk  # noqa: E402

REFUSED = "prompt is too long: 1010 tokens > 1000 maximum"
OK = [TextDelta(content="Recovered."), StreamEnd(stop_reason="end_turn")]
# The harness runs its loop on h.CONV; the executor is a background turn
# only when the feedback key is THAT conversation's background key.
from app.utils import background_turn as bt  # noqa: E402
BG_KEY = bt.feedback_key(h.CONV)


def _errors(events):
    return [e for e in events if e.get("type") == "error"]


def test_the_chunk_is_tagged_and_relayable():
    chunk = build_context_limit_chunk(REFUSED)
    assert chunk["error"] == chunk["error_type"] == CONTEXT_SIZE_ERROR == "context_size_error"
    assert chunk["content"] == REFUSED and chunk["can_retry"] is False
    # server.py relays error_type from the chunk's ``error`` key.
    import json
    json.dumps(chunk)


@pytest.mark.asyncio
async def test_a_background_turn_refused_by_an_error_event_yields_the_tagged_chunk():
    provider, events = await h._run(
        [[ErrorEvent(message=REFUSED, error_type=ErrorType.CONTEXT_LIMIT)], OK], None,
        feedback_key=BG_KEY, hold_for_diff_apply=False)
    assert len(provider.calls) == 1, "a background turn is not recovered or re-sent"
    errs = _errors(events)
    assert len(errs) == 1, events
    assert errs[0]["error"] == CONTEXT_SIZE_ERROR, errs[0]
    assert errs[0]["content"] == REFUSED
    # Not held, not carded: no recovery record, no context_recovery frame.
    assert "recovery" not in errs[0]
    assert not [e for e in events if e.get("type") == "context_recovery"]


@pytest.mark.asyncio
async def test_a_background_turn_refused_by_a_raise_yields_the_tagged_chunk(monkeypatch):
    class Raising(h._Provider):
        async def stream_response(self, conversation, system_content, tools, config):
            self.calls.append(list(conversation))
            raise RuntimeError("ValidationException: " + REFUSED)
            yield  # noqa: unreachable -- makes this an async generator

    monkeypatch.setattr(h, "_Provider", Raising)
    provider, events = await h._run([[], OK], None, feedback_key=BG_KEY, hold_for_diff_apply=False)
    assert len(provider.calls) == 1
    errs = _errors(events)
    assert len(errs) == 1, events
    assert errs[0]["error"] == CONTEXT_SIZE_ERROR, errs[0]
    assert REFUSED in errs[0]["content"]


@pytest.mark.asyncio
async def test_positive_control_a_persons_turn_still_gets_the_recovery_record():
    """The same refusal on an ordinary turn with nothing to fold keeps the
    card path: an error that carries the recovery record."""
    hist = [{"role": "user", "content": "q0"}, {"role": "assistant", "content": "a0"},
            {"role": "user", "content": [{"type": "text", "text": "Go"}]}]
    provider, events = await h._run(
        [[ErrorEvent(message=REFUSED, error_type=ErrorType.CONTEXT_LIMIT)], OK], None, history=hist)
    errs = _errors(events)
    assert len(errs) == 1 and errs[0]["error"] == CONTEXT_SIZE_ERROR
    assert errs[0].get("recovery", {}).get("outcome") == "card"


@pytest.mark.asyncio
async def test_a_consent_refusal_is_shown_to_the_client_as_a_tool_result(bg_ask_mode):
    mgr = bg._manager()
    tool = bg._FakeHandoffWrite()
    tool.calls = []
    _p, events = await asyncio.wait_for(
        bg._run([bg._write_call("t1"), bg.FINAL], mgr, tool,
                feedback_key=bg.BG_KEY, hold_for_diff_apply=False),
        timeout=10)
    assert tool.calls == []                                   # control: it was refused
    shown = [e for e in events if e.get("type") == "tool_display"
             and e.get("tool_name") == "handoff_write"]
    assert shown, "the refusal produced no tool_display; the client sees no handoff_write call at all"
    assert "refused" in str(shown[0].get("result", "")).lower()


@pytest.fixture
def bg_ask_mode(tmp_path, monkeypatch):
    from app.utils import consent_gate as cg
    cg.reset_for_tests(tmp_path / "consents")
    monkeypatch.setattr(cg, "_consent_config",
                        lambda: {"tools": {"handoff_write": {"default": cg.MODE_ASK}}})
    monkeypatch.setattr(cg, "DEFAULT_TTL_MS", 60_000)
    yield
    cg.reset_for_tests()
