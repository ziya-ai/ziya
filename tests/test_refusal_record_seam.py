"""A provider refusal reaches the user as a record, wherever in the response
it lands (design/refusal-diagnostics.md).

Seams, in order: the real ``stream_with_tools`` loop (scripted provider from
tests/test_refusal_category_gate.py) -> the error chunk it yields -> the
frame the server builds from that chunk -> the message a server-started turn
saves.  tests/test_refusal_record.py covers the record itself.

Two defects these were written against:

* The executor knew where a refusal landed and what had been sent, and
  reported one sentence naming the category.
* A refusal that arrived after answer text had streamed was not reported at
  all.  The decider's text branch never looked at the stop reason: a
  non-prefill model's turn ended as if complete, a prefill model was sent a
  second request to continue the refused text, and tool calls written before
  the refusal were run.

The loop tests fail until the executor diff is applied, and the request-id
test until the Bedrock diff is.
"""
import json
from pathlib import Path
from unittest.mock import patch

import pytest

import tests.test_refusal_category_gate as gate
from app.providers.base import (
    ProviderConfig, StreamEnd, TextDelta, ThinkingDelta, ToolUseEnd, ToolUseInput,
    ToolUseStart,
)
from app.utils import overflow_collect as oc
from app.utils import refusal_details as rd
from app.utils import server_turn as st
from tests.test_refusal_category_gate import bedrock_provider  # noqa: F401 -- fixture
from tests.test_server_turn import (  # noqa: F401 -- env is a fixture
    B, DONE, _disk, _write, env, factory, resolve, sse, text, wait_done,
)

TOOL = gate.TOOL
EXPL = "This request triggered restrictions on violative cyber content."
ROOT = Path(__file__).resolve().parents[1]


async def run(script, prefill=True, request_id=None):
    make = gate._make_executor

    def _make(provider):
        ex = make(provider)
        ex.model_config["supports_assistant_prefill"] = prefill
        if request_id:
            provider.last_request_id = request_id
        return ex
    with patch.object(gate, "_make_executor", _make):
        return await gate._run(script)


def refusal_of(events):
    """The one error chunk of the turn, which must be followed by its end."""
    kinds = [e.get("type") for e in events]
    assert kinds.count("error") == 1, kinds
    at = kinds.index("error")
    assert kinds[at + 1] == "stream_end", kinds[at:]
    return events[at]


def refused(category="cyber", explanation=EXPL):
    return StreamEnd(stop_reason="refusal", stop_category=category, stop_explanation=explanation)


def tool_call():
    return [ToolUseStart(id="t9", name=TOOL, index=1),
            ToolUseInput(partial_json='{"value": "x"}', index=1),
            ToolUseEnd(id="t9", name=TOOL, input={"value": "x"}, index=1)]


# ── the loop ──────────────────────────────────────────────────────────────

@pytest.mark.asyncio
async def test_a_refusal_during_reasoning_reports_where_it_landed():
    """The reported case: reasoning streams, then the classifier stops it."""
    provider, events = await run(
        [[ThinkingDelta(content="weighing the request"), refused()], gate._final()],
        request_id="req-9")
    assert len(provider.calls) == 1, "a cyber refusal must not be resubmitted"
    assert gate._of(events, "thinking"), "control: the reasoning did stream"
    chunk = refusal_of(events)
    assert (chunk["error"], chunk["error_type"], chunk["can_retry"]) == ("refusal", "refusal", False)
    rec = chunk["refusal"]
    assert (rec["phase"], rec["iteration"], rec["category"], rec["explanation"]) == (
        "reasoning", 0, "cyber", EXPL)
    assert rec["streamed"] == {"thinking": True, "textChars": 0, "toolCalls": 0}
    assert rec["streamedSeconds"] is not None and rec["elapsedSeconds"] >= rec["streamedSeconds"]
    assert (rec["model"], rec["provider"], rec["requestId"]) == ("test-model", "scripted", "req-9")
    assert rec["newInRequest"]["basis"] == "first_request"
    assert rec["sent"]["systemChars"] == len(gate.SYSTEM)
    assert rec["sent"]["fileContextChars"] > 5000 and rec["sent"]["messages"] == 1
    assert rec["billing"] == "partial" and rec["retry"] == "not_retried_category"
    assert chunk["content"] == rec["summary"] and EXPL in chunk["content"]


@pytest.mark.asyncio
async def test_a_refusal_after_a_tool_round_names_what_that_round_added():
    provider, events = await run(
        [gate._think_then_tool(), [refused("cyber", "Blocked.")], gate._final()])
    assert len(provider.calls) == 2
    assert gate._of(events, "tool_start"), "control: the first round's tool ran"
    rec = refusal_of(events)["refusal"]
    assert (rec["phase"], rec["iteration"], rec["billing"]) == ("before_output", 1, "none")
    assert rec["streamedSeconds"] is None
    new = rec["newInRequest"]
    assert (new["basis"], new["count"]) == ("previous_request", 1)
    assert TOOL in new["items"][0]["tool"] and new["items"][0]["chars"] >= 2
    assert rec["actions"][0]["id"] == "mute_exchange"


@pytest.mark.asyncio
@pytest.mark.parametrize("prefill", [True, False])
async def test_a_refusal_mid_answer_ends_the_turn_and_is_reported(prefill):
    provider, events = await run(
        [[TextDelta(content="Here is how you"), refused("cyber", "Blocked.")], gate._final()],
        prefill=prefill)
    assert "Here is how you" in gate._text(events), "control: the text did stream"
    # Unfixed: a second request continued the refused text (prefill), or the
    # turn ended with no error at all (no prefill).
    assert len(provider.calls) == 1
    assert "All done." not in gate._text(events)
    rec = refusal_of(events)["refusal"]
    assert rec["phase"] == "answer" and rec["streamed"]["textChars"] == len("Here is how you")
    assert "incomplete" in rec["when"]


@pytest.mark.asyncio
async def test_a_retryable_category_is_not_retried_once_output_has_started():
    provider, events = await run(
        [[TextDelta(content="Partial answer."), refused("reasoning_extraction")], gate._final()])
    assert len(provider.calls) == 1 and not gate._of(events, "refusal_recovery")
    rec = refusal_of(events)["refusal"]
    assert (rec["recoverable"], rec["retry"]) == (True, "not_retried_started")
    # Control: with nothing streamed the same category is retried.
    provider, events = await run([[refused("reasoning_extraction")], gate._final()])
    assert len(provider.calls) == 2 and gate._of(events, "refusal_recovery")
    assert "All done." in gate._text(events)


@pytest.mark.asyncio
@pytest.mark.parametrize("preamble", ["Scanning.", ""])
async def test_tool_calls_written_before_a_refusal_are_not_run(preamble):
    opening = [TextDelta(content=preamble)] if preamble else []
    provider, events = await run([opening + tool_call() + [refused()], gate._final()])
    assert not gate._of(events, "tool_start"), "a tool call from a refused response was run"
    assert len(provider.calls) == 1
    rec = refusal_of(events)["refusal"]
    assert rec["phase"] == "tool_call" and rec["streamed"]["toolCalls"] == 1
    assert "was not run" in rec["when"]
    # Control: the same call without the refusal does run.
    provider, events = await run(
        [opening + tool_call() + [StreamEnd(stop_reason="tool_use")], gate._final()])
    assert gate._of(events, "tool_start") and len(provider.calls) == 2


@pytest.mark.asyncio
async def test_the_ladder_reports_the_retries_it_actually_sent():
    provider, events = await run(
        [gate._think_then_tool(), [refused(None, None)], [refused(None, None)],
         [refused(None, None)], gate._final()])
    recoveries = gate._of(events, "refusal_recovery")
    assert recoveries, "control: the ladder ran"
    rec = refusal_of(events)["refusal"]
    assert rec["retries"] == len(recoveries) == len(provider.calls) - 2
    assert (rec["retry"], rec["category"], rec["recoverable"]) == ("retried", None, True)
    assert "with reduced context" in rec["summary"]


# ── the frame ─────────────────────────────────────────────────────────────

@pytest.mark.asyncio
async def test_the_error_frame_carries_the_record():
    _provider, events = await run([[ThinkingDelta(content="hm"), refused()], gate._final()])
    chunk = refusal_of(events)
    # The expression app/server.py builds the frame with.
    frame = {'error': chunk.get('content', 'Unknown error'),
             'error_type': chunk.get('error', 'unknown'),
             'can_retry': chunk.get('can_retry', False),
             'retry_message': chunk.get('retry_message', ''), **oc.relay_fields(chunk)}
    wire = json.loads(json.dumps(frame))
    assert wire["error_type"] == "refusal" and wire["refusal"]["phase"] == "reasoning"
    assert wire["error"] == wire["refusal"]["summary"]
    source = (ROOT / "app" / "server.py").read_text()
    at = source.index("**relay_fields(chunk)")
    line = source[source.rindex("\n", 0, at):at]
    assert "chunk.get('error', 'unknown')" in line and "chunk.get('content'" in line


# ── a server-started turn ─────────────────────────────────────────────────

def _frames(*before):
    chunk = rd.refusal_chunk(category="cyber", explanation="Blocked.", thinking_seen=True)
    return [*before, sse({"error": chunk["content"], "error_type": "refusal",
                          "can_retry": False, **oc.relay_fields(chunk)}), DONE]


async def _server_turn(cid, frames):
    raw = _disk(B, cid)
    raw["messages"].append({"id": "h9", "role": "human", "content": "go on", "timestamp": 9})
    _write(B, cid, raw)
    await st.start_server_turn(cid, {"kind": "spawn"}, stream_factory=factory(frames, {}),
                               resolve_model=resolve)
    await wait_done(cid)
    return _disk(B, cid)["messages"][-1]


@pytest.mark.asyncio
async def test_a_server_started_turn_saves_the_record_with_its_error(env):
    _src, cid = env
    msg = await _server_turn(cid, _frames(sse({"type": "thinking", "content": "weighing"})))
    assert msg["turnStatus"] == "error"
    assert msg["refusal"]["category"] == "cyber" and msg["refusal"]["phase"] == "reasoning"
    assert msg["content"].startswith("⚠️ This turn ended with an error: Stopped by")
    assert msg["turnError"].startswith("Stopped by the provider's safety classifier")


@pytest.mark.asyncio
async def test_a_server_started_turn_with_partial_text_keeps_the_text(env):
    """The card replaces the message body, so it is attached only when the
    turn produced nothing else."""
    _src, cid = env
    msg = await _server_turn(cid, _frames(text("a partial answer")))
    assert msg["content"] == "a partial answer" and "refusal" not in msg
    assert msg["turnStatus"] == "error" and "cyber" in msg["turnError"]


# ── the request id ────────────────────────────────────────────────────────

@pytest.mark.asyncio
async def test_bedrock_keeps_the_request_id_of_the_stream(bedrock_provider):  # noqa: F811
    chunks = [
        gate._bedrock_chunk({"type": "message_delta", "delta": {
            "stop_reason": "refusal", "stop_sequence": None,
            "stop_details": {"type": "refusal", "category": "cyber", "explanation": EXPL}},
            "usage": {"output_tokens": 0}}),
        gate._bedrock_chunk({"type": "message_stop"}),
    ]
    response = {"body": iter(chunks), "ResponseMetadata": {"RequestId": "req-abc"}}
    events = [e async for e in bedrock_provider._parse_stream(
        response, ProviderConfig(max_output_tokens=100))]
    assert [e.stop_category for e in events if isinstance(e, StreamEnd)] == ["cyber"]
    assert bedrock_provider.last_request_id == "req-abc"
    # A stream with no metadata does not keep the previous request's id.
    events = [e async for e in bedrock_provider._parse_stream(
        {"body": iter(chunks)}, ProviderConfig(max_output_tokens=100))]
    assert bedrock_provider.last_request_id is None
