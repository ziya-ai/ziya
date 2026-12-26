"""A tool call as the turn loop handles it, run (app/agents/turn_loop/).

From the stream (``stream.handle_content_delta``,
``stream_tool_call.complete_tool_call``) to the batch that runs it
(``tools.run_pending_tools``): arguments are repaired against the tool's
schema and then validated on the same schema; each queued call is offered
to the turn's prestarter, which the batch is handed and which is discarded
afterwards; what the batch emits reaches the consumer unchanged.

These replace source-text assertions that read the same contracts out of
the loop's text (in test_tool_arg_schema_coercion, test_tool_prestart,
test_tool_batch_group_chrome, test_tool_gating, test_stall_report_2026_12_07,
test_native_thinking_gates_inline_scanner and test_thinking_tools_binding).
They drive the real loop with the scripted provider of
tests/test_stream_loop_characterization.py.
"""
import json
from unittest.mock import MagicMock, patch

import pytest

from app.providers.base import (
    StreamEnd, TextDelta, ThinkingDelta, ToolUseEnd, ToolUseInput, ToolUseStart)
from app.utils.inline_thinking import TAG_NAMES
from tests.test_stream_loop_characterization import TOOL, _FakeTool, _run, _text, _tool_round

SCHEMA = {"type": "object", "properties": {"count": {"type": "integer"}}, "required": ["count"]}
OPEN, CLOSE = "<" + TAG_NAMES[-1] + ">", "</" + TAG_NAMES[-1] + ">"


class _SchemaTool(_FakeTool):
    def __init__(self):
        super().__init__(TOOL)
        self.metadata = {"input_schema": SCHEMA}


def _call(tid, *pieces):
    evs = [ToolUseStart(id=tid, name=TOOL, index=0)]
    evs += [ToolUseInput(partial_json=p, index=0) for p in pieces]
    return evs + [ToolUseEnd(id=tid, name=TOOL, input={}, index=0), StreamEnd(stop_reason="tool_use")]


def _recording_tool(seen, extra=()):
    async def execute(ctx):
        seen.append(dict(ctx.args))
        for ev in extra:
            yield dict(ev)
        yield {"type": "tool_start", "tool_name": ctx.actual_tool_name, "tool_id": ctx.tool_id}
        yield {"type": "_tool_result", "tool_id": ctx.tool_id, "tool_name": ctx.tool_name,
               "result": "ok:" + ctx.tool_id}
    return execute


def _with_tools(loads, tool_cls=_FakeTool):
    def prepare(ex):
        async def load(*a, **k):
            loads.append(k)
            return [tool_cls() if tool_cls is not _FakeTool else _FakeTool(TOOL)], \
                [{"name": TOOL}], set(), set(), set()
        ex._load_and_prepare_tools = load
    return prepare


# -- arguments --------------------------------------------------------------------

@pytest.mark.asyncio
async def test_a_quoted_integer_is_repaired_before_validation_and_runs_typed():
    seen = []
    trace = await _run([_call("c1", '{"count": "5"}'), _text("Done.")],
                       prepare=_with_tools([], _SchemaTool), tool_executor=_recording_tool(seen))
    assert seen == [{"count": 5}]                  # typed, and it ran
    assert trace["model_calls"] == 2


@pytest.mark.asyncio
async def test_arguments_that_fail_the_schema_are_not_run_and_the_model_is_told():
    seen = []
    trace, provider, events, _ex = await _run(
        [_call("c1", '{"other": 1}'), _text("With count next time.")],
        prepare=_with_tools([], _SchemaTool), tool_executor=_recording_tool(seen), raw=True)
    assert seen == []
    told = json.dumps(provider.calls[1])
    assert "count" in told and "ok:c1" not in told
    start = next(e for e in events if e.get("type") == "tool_start")
    assert '"other"' in json.dumps(start)                          # the user sees the attempt as sent


@pytest.mark.asyncio
async def test_the_tool_set_is_loaded_with_the_allowlist_and_the_conversation():
    loads = []
    await _run([_text("Hi.")], prepare=_with_tools(loads), tool_allowlist=[TOOL],
               conversation_id="tc-conv")
    assert loads and all(k.get("tool_allowlist") == [TOOL] and k.get("conversation_id") == "tc-conv"
                         for k in loads)


# -- the prestarter and the batch -----------------------------------------------------

@pytest.mark.asyncio
async def test_each_queued_call_is_offered_and_the_batch_gets_that_prestarter():
    from app.utils import tool_prestart
    made, handed = [], []

    class Rec(tool_prestart.ToolPrestarter):
        def __init__(self, *a, **k):
            super().__init__(*a, **k)
            self.offered, self.discards = [], 0
            made.append(self)

        def offer(self, ctx):
            self.offered.append(ctx.tool_id)
            return super().offer(ctx)

        async def discard(self):
            self.discards += 1
            await super().discard()

    import app.tool_batch as tb
    real = tb.run_tool_batch

    def spy(*a, **k):
        handed.append(k.get("prestarted"))
        return real(*a, **k)

    with patch("app.utils.tool_prestart.ToolPrestarter", Rec), patch("app.tool_batch.run_tool_batch", spy):
        await _run([_tool_round("a1", "a2"), _text("Done.")])
        with_calls = [p for p in made if p.offered]
        assert [p.offered for p in with_calls] == [["a1", "a2"]]
        assert handed == with_calls                 # the batch is handed the same one
        # Discarded when the batch is done, not only when the next iteration
        # starts: a turn whose last iteration ran tools has no next one.
        made.clear()
        await _run([_tool_round("b1"), _text("never sent")], env={"ZIYA_MAX_TOOL_ITERATIONS": "1"})
        assert [p.offered for p in made if p.offered] == [["b1"]]
        assert all(p.discards >= 1 for p in made if p.offered)


@pytest.mark.asyncio
async def test_what_the_batch_emits_reaches_the_consumer_unchanged():
    extra = [{"type": "tool_group_end", "group": 0, "marker": "kept"}]
    _t, _p, events, _ex = await _run([_tool_round("t1"), _text("Done.")],
                                     tool_executor=_recording_tool([], extra), raw=True)
    assert {"type": "tool_group_end", "group": 0, "marker": "kept"} in events


# -- what the stream does with the pieces --------------------------------------------

@pytest.mark.asyncio
async def test_argument_pieces_are_logged_one_at_a_time_not_accumulated():
    """A stall report (2026-12-07) found a log line formatting the whole
    accumulated input on every piece: quadratic in the arguments' size."""
    log = MagicMock()
    with patch("app.agents.turn_loop.stream.logger", log):
        await _run([_call("c1", '{"value": "AAAA', 'BBBB"}'), _text("Done.")])
    lines = [str(c.args[0]) for lv in ("debug", "info") for c in getattr(log, lv).call_args_list if c.args]
    assert any("AAAA" in ln for ln in lines) and any("BBBB" in ln for ln in lines)   # control
    assert not any("AAAABBBB" in ln for ln in lines)


@pytest.mark.asyncio
@pytest.mark.parametrize("native, shown", [(True, True), (False, False)])
async def test_after_native_reasoning_a_tag_in_the_text_is_content(native, shown):
    lead = [ThinkingDelta(content="plan")] if native else []
    body = "The tag " + OPEN + "x" + CLOSE + " is content\n"
    trace = await _run([lead + [TextDelta(content=body), StreamEnd(stop_reason="end_turn")]])
    text = "".join(e.get("content", "") for e in trace["events"] if e.get("type") == "text")
    assert (OPEN in text) is shown


@pytest.mark.asyncio
async def test_the_request_records_the_tools_a_continuation_must_resend():
    trace, provider, _e, ex = await _run([_text("Hi.")], prepare=_with_tools([]), raw=True)
    assert ex._turn_request_tools == provider.tools_sent[-1] == [{"name": TOOL}]


@pytest.mark.asyncio
@pytest.mark.parametrize("pieces", [('{"value": "cut',), ()], ids=["cut_off", "no_arguments"])
async def test_five_rejected_rounds_in_a_row_tell_the_model_to_answer_without_tools(pieces):
    rounds = [_call(f"c{i}", *pieces) for i in range(5)]
    trace, provider, _e, _ex = await _run(rounds + [_text("Answer.")], raw=True)
    guidance = "Do not attempt to use tools."
    assert guidance not in json.dumps(provider.calls[4])       # control: not before the fifth
    assert guidance in json.dumps(provider.calls[5])
