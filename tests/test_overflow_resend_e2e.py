"""A refused request is recovered and re-sent by the real streaming loop
(app/utils/overflow_resend.py wired into StreamingToolExecutor).

Drives ``stream_with_tools`` with a scripted provider (the harness in
tests/test_await_diff_apply.py).  tests/test_overflow_resend.py covers
``recover`` itself; this covers the hop it could not: the executor calls
it, sends the request again, and the turn goes on.
"""
import os
import sys

import pytest

sys.path.insert(0, os.path.dirname(__file__))
import test_await_diff_apply as h  # noqa: E402

from app.providers.base import ErrorEvent, ErrorType, StreamEnd, TextDelta  # noqa: E402
from app.utils import handoff_prelude as hp  # noqa: E402
from app.utils import overflow_resend as orr  # noqa: E402
from app.utils import tool_history_rewrite as thr  # noqa: E402
from tests.test_tributary_fold import A, FINAL, GATED, H, _quest  # noqa: E402

REFUSED = "prompt is too long: 1010 tokens > 1000 maximum"
OK = [TextDelta(content="Recovered."), StreamEnd(stop_reason="end_turn")]


def refusal(message=REFUSED):
    return [ErrorEvent(message=message, error_type=ErrorType.CONTEXT_LIMIT)]


@pytest.fixture(autouse=True)
def _clean(monkeypatch):
    monkeypatch.delenv("ZIYA_OVERFLOW_RECOVERY", raising=False)
    monkeypatch.setattr(orr, "_chars_per_token", lambda tokens, chars: 4.0)

    def wipe():
        orr._reset_for_tests()
        hp.clear_pressure_cache()
        thr.clear_fold_savings()
    wipe()
    yield
    wipe()


def history(foldable=True):
    """The turn's message list as the executor holds it, with the history
    prepared (and its foldable spans stashed) as build_messages does."""
    first = A(_quest()) if foldable else A("a plain answer")
    hist = [H("q0"), first, H("q1"), A("a1"), H("q2"), A("a2")]
    out = thr.rewrite_tool_history(hist, elide_redundant=True, fold=GATED, conversation_id=h.CONV)
    conv = [{"role": "user" if m["type"] == "human" else "assistant", "content": m["content"]}
            for m in out]
    # A later reply of the conversation, signed over the unfolded history.
    conv[-1] = {"role": "assistant", "content": [
        {"type": "thinking", "thinking": "plan", "signature": "sig"},
        {"type": "text", "text": "a2"}]}
    return conv + [{"role": "user", "content": [{"type": "text", "text": "Go"}]}]


def said(events):
    return "".join(e.get("content", "") for e in events if e.get("type") == "text")


def flat(conv):
    return "".join(str(m.get("content")) for m in conv)


@pytest.mark.asyncio
async def test_a_refused_request_is_folded_resent_and_the_turn_goes_on():
    provider, events = await h._run([refusal(), OK], None, history=history())
    assert len(provider.calls) == 2, "the turn ended on the refusal"
    assert "grep line 007" in flat(provider.calls[0])               # the fixture sent it
    assert "tributary tb-" not in flat(provider.calls[0])
    resent = flat(provider.calls[1])
    assert "grep line 007" not in resent and "tributary tb-" in resent and FINAL in resent
    # Signed thinking after the changed message would be refused; it is gone.
    assert "'thinking'" not in resent and "a2" in resent
    assert not [e for e in events if e.get("type") == "error"]
    text = said(events)
    assert "Context Recovery" in text and text.rstrip().endswith("Recovered.")
    # The turn was not left marked as ended by overflow.
    assert not hp.pop_context_overflow(h.CONV)


@pytest.mark.asyncio
async def test_a_refusal_with_nothing_to_fold_still_ends_in_the_error():
    provider, events = await h._run([refusal(), OK], None, history=history(foldable=False))
    assert len(provider.calls) == 1
    errors = [e for e in events if e.get("type") == "error"]
    assert "Context Recovery" not in said(events)
    # The error carries the recovery record the client renders as a card.
    assert len(errors) == 1 and errors[0]["error"] == "context_size_error"
    rec = errors[0]["recovery"]
    assert rec["outcome"] == "card" and rec["attempts"][-1]["tokens"] == 1010
    assert rec["turnCount"] == 4 and rec["destinations"]["resume"]["fits"] is False


@pytest.mark.asyncio
async def test_switched_off_the_refusal_ends_the_turn(monkeypatch):
    monkeypatch.setenv("ZIYA_OVERFLOW_RECOVERY", "0")
    provider, events = await h._run([refusal(), OK], None, history=history())
    assert len(provider.calls) == 1 and [e for e in events if e.get("type") == "error"]


@pytest.mark.asyncio
async def test_a_refusal_that_names_no_token_count_is_recovered_against_the_limit():
    """"Input is too long for requested model" carries no figures; the
    model's limit is the floor of what was sent."""
    from unittest.mock import patch
    # The ceiling the executor records the refusal against.
    with patch("app.agents.models.ModelManager.get_model_settings",
               return_value={"max_input_tokens": 1000}):
        provider, events = await h._run(
            [refusal("Input is too long for requested model."), OK], None, history=history())
    assert hp.get_context_pressure_detail(h.CONV) is not None
    assert len(provider.calls) == 2
    assert "tributary tb-" in flat(provider.calls[1])
    assert not [e for e in events if e.get("type") == "error"]


@pytest.mark.asyncio
async def test_a_provider_that_raises_the_refusal_is_recovered_too(monkeypatch):
    """Some providers raise instead of yielding an error event; the loop's
    exception handler makes the same recovery.  Fails until the executor
    diff for the raise path is applied."""
    class Raising(h._Provider):
        async def stream_response(self, conversation, system_content, tools, config):
            if not self.calls:
                self.calls.append(__import__("copy").deepcopy(conversation))
                raise RuntimeError("ValidationException: " + REFUSED)
            async for ev in super().stream_response(conversation, system_content, tools, config):
                yield ev
    monkeypatch.setattr(h, "_Provider", Raising)
    provider, events = await h._run([[], OK], None, history=history())
    assert len(provider.calls) == 2, "the turn ended on the raised refusal"
    assert "tributary tb-" in flat(provider.calls[1])
    assert not [e for e in events if e.get("type") == "error"]
    assert "Context Recovery" in said(events) and "Recovered." in said(events)
