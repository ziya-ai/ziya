"""Where the turn loop delivers feedback, run (app/agents/turn_loop/).

Feedback the user sends while a turn runs is put into the conversation at
one of five points, and each sends a ``feedback_delivered`` ack naming the
ids it delivered, so the browser retires exactly those messages:

  * the start of an iteration (``iteration.iteration_head``);
  * after a tool round (``outcome.after_tools``);
  * at a tool boundary, staged by the tool runner and injected with the
    tool results (``accounting.append_iteration_messages``);
  * before the turn ends with text (``outcome.deliver_pre_end_feedback``);
  * before the turn gives up on fabricated tool output
    (``outcome.retry_after_hallucination``).

Staged feedback the turn never injected is recovered at teardown
(``end.end_turn``), and no ack is sent for it.

These replace source-text assertions that read the same contracts out of
the loop's text (in test_feedback_ack_ids and test_feedback_delivery_paths).
They drive the real loop with the scripted provider of
tests/test_stream_loop_characterization.py.
"""
import json
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

from app.providers.base import ErrorEvent, ToolUseEnd, ToolUseInput, ToolUseStart
from tests.test_stream_loop_characterization import TOOL, _run, _text, _tool_round

FABRICATED = "SECURITY BLOCK: command rm is not allowed"


def _feedback(key, *items):
    def deliver():
        from app.server import pending_feedback_lists
        pending_feedback_lists.setdefault(key, []).extend(
            {"type": "feedback", "message": m, "feedback_id": i} for m, i in items)
    return deliver


async def _staging_tool(ctx):
    """The tool boundary as tool_execution does it for non-stop feedback:
    drain, stage for injection after the tool results, run nothing."""
    for fb in ctx.drain_feedback_fn():
        ctx.deferred_feedback.append(fb.get("message", ""))
        ctx.deferred_feedback_items.append(fb)
        ctx.feedback_received = True
    yield {"type": "tool_start", "tool_name": ctx.actual_tool_name, "tool_id": ctx.tool_id}
    yield {"type": "_tool_result", "tool_id": ctx.tool_id,
           "tool_name": ctx.tool_name, "result": "skipped for feedback"}


async def _drive(script, key, items_at=None, **kw):
    hooks = {call: _feedback(key, *items) for call, items in (items_at or {}).items()}
    if "conversation_id" not in kw:
        kw["feedback_key"] = key
    trace, provider, events, ex = await _run(script, hooks=hooks, raw=True, **kw)
    return SimpleNamespace(
        trace=trace, provider=provider, events=events,
        acks=[e for e in events if isinstance(e, dict) and e.get("type") == "feedback_delivered"])


def _sent(provider, call):
    return json.dumps(provider.calls[call], ensure_ascii=False)


def _assistant_copies(conv, text):
    return sum(1 for m in conv if m.get("role") == "assistant" and text in json.dumps(m.get("content")))


@pytest.mark.asyncio
async def test_at_the_start_of_an_iteration():
    r = await _drive([_text(FABRICATED), _text("Fine.")], "fd-head",
                     {0: [("use B", "id-head")]})
    assert [a["feedback_ids"] for a in r.acks] == [["id-head"]]
    assert "[User feedback]: use B" in _sent(r.provider, 1)


@pytest.mark.asyncio
async def test_after_a_tool_round_with_the_reply_in_the_conversation_once():
    # The feedback arrives while the round that writes "Second." streams.
    r = await _drive([_tool_round("t1"), _tool_round("t2", text="Second."), _text("Done.")],
                     "fd-tools", {1: [("narrow it", "id-tools")]})
    assert [a["feedback_ids"] for a in r.acks] == [["id-tools"]]
    conv = r.provider.calls[2]
    assert "[User feedback]: narrow it" in _sent(r.provider, 2)
    assert _assistant_copies(conv, "Second.") == 1


@pytest.mark.asyncio
async def test_staged_at_a_tool_boundary_is_acked_where_it_is_injected_and_once():
    r = await _drive([_tool_round("t1"), _tool_round("t2"), _text("Done.")], "fd-staged",
                     {0: [("stop using grep", "id-staged")]}, tool_executor=_staging_tool)
    assert [a["feedback_ids"] for a in r.acks] == [["id-staged"]]       # not again next round
    types = [e.get("type") for e in r.events if isinstance(e, dict)]
    assert types.index("tool_start") < types.index("feedback_delivered")
    conv = r.provider.calls[1]
    at = next(i for i, m in enumerate(conv)
              if "[User feedback during tool execution]: stop using grep" in json.dumps(m["content"]))
    assert any(b.get("type") == "tool_result" for b in conv[at - 1]["content"])   # after the results
    assert "stop using grep" not in json.dumps(r.provider.calls[2][at + 1:])     # injected once


@pytest.mark.asyncio
async def test_before_the_turn_ends_one_ack_names_the_whole_batch():
    r = await _drive([_text("First answer."), _text("Revised.")], "fd-pre-end",
                     {0: [("also A", "id-a"), ("also B", "id-b")]})
    assert [a["feedback_ids"] for a in r.acks] == [["id-a", "id-b"]]
    assert "[User feedback]: also A also B" in _sent(r.provider, 1)
    assert _assistant_copies(r.provider.calls[1], "First answer.") == 1


@pytest.mark.asyncio
async def test_before_giving_up_on_fabricated_output_one_ack_names_the_batch():
    r = await _drive([_text(FABRICATED)] * 3 + [_text("A real answer.")], "fd-halluc",
                     {2: [("stop guessing", "id-h1"), ("run it", "id-h2")]})
    assert [a["feedback_ids"] for a in r.acks] == [["id-h1", "id-h2"]]
    assert r.trace["model_calls"] == 4 and "[User feedback]: stop guessing run it" in _sent(r.provider, 3)


@pytest.mark.asyncio
async def test_staged_feedback_the_turn_never_injected_is_recovered_not_acked():
    """The provider fails after the tool call: the batch runs (and stages),
    and the turn ends before the injection point."""
    cut_off = [ToolUseStart(id="t1", name=TOOL, index=0),
               ToolUseInput(partial_json='{"value": "t1"}', index=0),
               ToolUseEnd(id="t1", name=TOOL, input={"value": "t1"}, index=0),
               ErrorEvent(message="backend refused the request")]
    log = MagicMock()
    with patch("app.agents.turn_loop.end.logger", log):
        r = await _drive([cut_off, _text("never sent")], "fd-recover",
                         {0: [("keep it short", "id-r")]}, tool_executor=_staging_tool,
                         conversation_id="fd-recover")
    assert r.trace["model_calls"] == 1 and r.acks == []
    warnings = " ".join(str(c.args[0]) for c in log.warning.call_args_list)
    assert "FEEDBACK_STAGED_RECOVERY: 1 feedback item(s)" in warnings
    # It is left for the browser to resubmit, and the log says who does.
    assert "FEEDBACK_STRAGGLER: 1 feedback item(s)" in warnings
    assert "FeedbackRecoveryWatcher" in warnings
