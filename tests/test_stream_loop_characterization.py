"""
Characterisation tests for ``StreamingToolExecutor._stream_with_tools_impl``.

Purpose.  The loop is being decomposed into phases
(design/stream-loop-decomposition.md).  Each extraction must leave the two
outermost surfaces of the loop unchanged:

  * what the consumer SEES: the sequence of yielded events;
  * what the model is SENT: the conversation handed to the provider on each
    model call.

Each scenario scripts the provider (one event list per model call), runs the
real loop, and compares a normalised trace of both surfaces with the golden
file ``tests/fixtures/stream_loop_golden.json``.  A mismatch after a
refactor is a behaviour change: either fix the refactor or, when the change
is intended, regenerate with ``ZIYA_UPDATE_STREAM_GOLDEN=1`` and review the
golden diff.

What is real and what is stubbed.  Real: the whole loop body, tool_use block
assembly, the tool batch runner, tool_result message building, feedback
drains, budget notices, the no-tool decider and every side effect it
triggers.  Stubbed (as in test_stream_loop_recovery_seam.py): tool loading,
``execute_single_tool`` at the tool boundary, provider config and usage
handling, the content optimizer.

The golden trace holds no wall-clock values: ``timestamp`` and timing fields
are dropped by ``_norm_event``.
"""
import copy
import json
import os
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from app.providers.base import (
    ErrorEvent, ProcessingEvent, StreamEnd, TextDelta, ThinkingBlock, ThinkingDelta,
    ToolUseEnd, ToolUseInput, ToolUseStart, UsageEvent,
)
# Imported here, before any patch: app.tool_batch binds execute_single_tool
# at import, and the batch runner (and the prestarter, through it) calls
# THAT binding.  Patching app.tool_execution alone stubs the tool boundary
# only when app.tool_batch happens to be imported for the first time inside
# the patch, i.e. only when this file runs alone, and then leaves the stub
# bound in app.tool_batch for the rest of the process.
import app.tool_batch  # noqa: E402,F401

GOLDEN = Path(__file__).parent / "fixtures" / "stream_loop_golden.json"
UPDATE = os.environ.get("ZIYA_UPDATE_STREAM_GOLDEN") == "1"
TOOL = "fake_tool"
# Event fields that carry wall-clock or per-process values.
_VOLATILE = {"timestamp", "elapsed_seconds", "duration_ms", "elapsed_ms", "ts"}


class _ScriptedProvider:
    """One pre-written event list per model call; records what it was sent.
    ``hooks[i]`` runs at the start of call ``i`` (used to deliver feedback at
    a known point).  A call past the end of the script yields nothing."""
    provider_name = "scripted"

    def __init__(self, script, hooks=None):
        self.script = list(script)
        self.hooks = dict(hooks or {})
        self.calls = []
        self.systems = []         # system prompt of each model call
        self.tools_sent = []      # tool definitions of each model call
        self.measure_calls = []   # (framework system text, tool names) per baseline probe

    def measure_baseline_tokens(self, system_text, tools):
        self.measure_calls.append(
            [system_text, sorted(t.get("name", "?") for t in tools or [])])
        return 4321

    async def stream_response(self, conversation, system_content, tools, config):
        idx = len(self.calls)
        self.calls.append(copy.deepcopy(conversation))
        self.systems.append(system_content)
        self.tools_sent.append(copy.deepcopy(tools))
        hook = self.hooks.get(idx)
        if hook:
            hook()
        for ev in (self.script[idx] if idx < len(self.script) else []):
            if isinstance(ev, BaseException):      # the model call fails here
                raise ev
            yield ev

    def build_assistant_message(self, text, tool_uses, thinking_blocks=None, **_placement):
        # _placement: text_index / text_segments, which a passback turn passes.
        content = [{"type": b.get("type")} for b in (thinking_blocks or [])]
        if text:
            content.append({"type": "text", "text": text})
        for tu in tool_uses:
            content.append({"type": "tool_use", "id": tu["id"],
                            "name": tu["name"], "input": tu["input"]})
        return {"role": "assistant", "content": content}

    def build_tool_result_message(self, tool_results):
        return {"role": "user", "content": [
            {"type": "tool_result", "tool_use_id": r["tool_use_id"],
             "content": r["content"]} for r in tool_results]}

    def supports_feature(self, name):
        return False

    def prepare_cache_control(self, messages, *a, **k):
        return messages


class _FakeTool:
    def __init__(self, name):
        self.name = name
        self.metadata = None


def _tool_round(*ids, text=None):
    """One model call that issues one tool_use per id, then stops for tools."""
    evs = [TextDelta(content=text)] if text else []
    for i, tid in enumerate(ids):
        evs += [ToolUseStart(id=tid, name=TOOL, index=i),
                ToolUseInput(partial_json='{"value": "%s"}' % tid, index=i),
                ToolUseEnd(id=tid, name=TOOL, input={"value": tid}, index=i)]
    return evs + [StreamEnd(stop_reason="tool_use")]


def _text(text, stop="end_turn"):
    return [TextDelta(content=text), StreamEnd(stop_reason=stop)]


def _long_text(n=60):
    """A reply of ``n`` text deltas: long enough that the loop's periodic
    mid-stream feedback check (every 50 events) runs inside it."""
    return [TextDelta(content=f"w{i} ") for i in range(n)] + [StreamEnd(stop_reason="end_turn")]


def _raw_tool_call(tid, partial_json, name=TOOL):
    """A tool call whose argument text is exactly ``partial_json``."""
    return [ToolUseStart(id=tid, name=name, index=0),
            ToolUseInput(partial_json=partial_json, index=0),
            ToolUseEnd(id=tid, name=name, input={}, index=0),
            StreamEnd(stop_reason="tool_use")]


EMPTY_CLEAN = [StreamEnd(stop_reason="end_turn")]
DROPPED = []


def _make_executor(provider):
    with patch.dict(os.environ, {"ZIYA_ENDPOINT": "bedrock", "ZIYA_MODEL": "sonnet3.7"}):
        with patch("app.streaming_tool_executor.StreamingToolExecutor.__init__",
                   return_value=None):
            from app.streaming_tool_executor import StreamingToolExecutor
            ex = StreamingToolExecutor.__new__(StreamingToolExecutor)
    ex.model_id = "test-model"
    ex.model_config = {"family": "claude", "max_output_tokens": 8192,
                       "supports_assistant_prefill": True}
    ex.bedrock = None
    ex.provider = provider
    ex._block_opening_buffer = ""
    ex._normalize_fence_spacing = lambda text, tracker, **kw: text
    ex._update_code_block_tracker = lambda text, tracker: None
    optimizer = MagicMock()
    optimizer.add_content.side_effect = lambda t: [t] if t else []
    optimizer.flush_remaining.return_value = ""
    ex._content_optimizer = optimizer
    ex._build_conversation_from_messages = MagicMock(return_value=(
        [{"role": "user", "content": [{"type": "text", "text": "Go"}]}], "system prompt"))
    ex._format_tools_for_api = MagicMock(return_value=[])
    ex._build_provider_config = MagicMock(return_value=MagicMock(max_output_tokens=8192))
    ex._handle_usage_event = MagicMock()
    ex._build_tool_reminder_message = MagicMock(
        return_value={"role": "user", "content": "reminder"})
    ex._load_and_prepare_tools = AsyncMock(
        return_value=([_FakeTool(TOOL)], [], set(), set(), set()))
    return ex


async def _fake_execute_single_tool(ctx):
    yield {"type": "tool_start", "tool_name": ctx.actual_tool_name, "tool_id": ctx.tool_id}
    if ctx.tool_id.startswith("fbk"):
        # As execute_single_tool does when it drains feedback at the tool
        # boundary: the message is staged, not injected, and the batch is told.
        item = {"type": "feedback", "message": "check B instead", "feedback_id": "f-mid"}
        ctx.deferred_feedback.append(item["message"])
        ctx.deferred_feedback_items.append(item)
        ctx.feedback_received = True
    yield {"type": "_tool_result", "tool_id": ctx.tool_id,
           "tool_name": ctx.tool_name, "result": "ok:" + ctx.tool_id}


def _norm_event(ev):
    if not isinstance(ev, dict):
        return {"type": type(ev).__name__}
    return {k: v for k, v in sorted(ev.items())
            if k not in _VOLATILE and isinstance(v, (str, int, bool, list, type(None)))}


def _norm_block(b):
    if not isinstance(b, dict):
        return str(b)
    t = b.get("type")
    if t == "text":
        return {"text": b.get("text")}
    if t == "tool_use":
        return {"tool_use": b.get("id"), "input": b.get("input")}
    if t == "tool_result":
        return {"tool_result": b.get("tool_use_id"), "content": b.get("content")}
    return {"type": t}


def _norm_conversation(conv):
    out = []
    for m in conv:
        c = m.get("content")
        out.append([m.get("role"), c if isinstance(c, str) else [_norm_block(b) for b in c or []]])
    return out


async def _run(script, *, hooks=None, env=None, feedback_key=None, provider_none=False,
               conversation_id=None, cancel_at_call=None, history=None, cap=2000,
               prepare=None, patches=(), tool_allowlist=None, raw=False,
               tool_executor=None):
    """Run the real loop against ``script`` and return its trace.

    ``tool_executor`` replaces the fake ``execute_single_tool`` (the tool
    boundary); ``prepare(executor)`` runs before the turn starts; ``patches`` are extra
    context managers held for the whole turn; ``raw=True`` also returns the
    provider, the events as yielded and the executor (for tests that assert
    on a collaborator, tests/test_turn_loop_error_paths.py)."""
    hooks = dict(hooks or {})
    cancel_event = None
    if cancel_at_call is not None:
        # As ^C does it: the event is set while that model call is running.
        import asyncio
        cancel_event = asyncio.Event()
        hooks[cancel_at_call] = cancel_event.set
    provider = _ScriptedProvider(script, hooks)
    ex = _make_executor(provider)
    if provider_none:
        ex.provider = None
    if prepare is not None:
        prepare(ex)
    if history is not None:
        ex._build_conversation_from_messages = MagicMock(
            return_value=(copy.deepcopy(history), "system prompt"))
    mgr = MagicMock()
    mgr.is_initialized = True
    events = []
    # A scenario with a conversation id reaches the baseline probe; give it
    # a calibrator of its own so the result does not depend on what an
    # earlier test taught the process-wide one.
    import tempfile
    from app.utils import baseline_single_flight
    from app.utils.token_calibrator import TokenCalibrator
    for _fam in baseline_single_flight.in_flight():   # a claim another test left
        baseline_single_flight.release(_fam)
    calibrator = TokenCalibrator(
        cache_file=os.path.join(tempfile.mkdtemp(prefix="char-cal-"), "cal.json"))
    import contextlib
    stack = contextlib.ExitStack()
    for p_ in patches:
        stack.enter_context(p_)
    with stack, patch.dict(os.environ, env or {}), \
            patch("app.utils.token_calibrator.get_token_calibrator", return_value=calibrator), \
            patch("app.mcp.manager.get_mcp_manager", return_value=mgr), \
            patch("app.tool_batch.execute_single_tool", tool_executor or _fake_execute_single_tool), \
            patch("app.streaming_tool_executor.StreamingToolExecutor._FEEDBACK_GRACE_SECONDS",
                  0, create=True):
        async for ev in ex.stream_with_tools(
                messages=[{"role": "user", "content": "Go"}], tools=[],
                conversation_id=conversation_id, feedback_key=feedback_key,
                cancel_event=cancel_event, tool_allowlist=tool_allowlist):
            events.append(ev)
            assert len(events) < cap, "runaway loop"
    trace = {"model_calls": len(provider.calls),
             "events": [_norm_event(e) for e in events],
             "sent": _as_deltas([_norm_conversation(c) for c in provider.calls])}
    if conversation_id:
        trace["baseline"] = {
            "probes": provider.measure_calls,
            "overhead_tokens": dict(calibrator.baseline_overhead_tokens),
            "measured": sorted(calibrator.baselines_measured),
            "tool_counts": dict(calibrator.baseline_tool_counts),
            "recalled_for_same_tools": bool(calibrator.recall_baseline("claude", [])),
        }
    if raw:
        return trace, provider, events, ex
    return trace


def _as_deltas(convs):
    """Each model call as ``{"keep": n, "then": [...]}``: the first ``n``
    messages are those of the previous call, unchanged, followed by
    ``then``.  The full conversations of a 40-call scenario repeat the same
    prefix 40 times; this stores each message once and still shows any
    rewrite of an earlier message (``keep`` drops)."""
    out, prev = [], []
    for conv in convs:
        n = 0
        while n < len(prev) and n < len(conv) and prev[n] == conv[n]:
            n += 1
        out.append({"keep": n, "then": conv[n:]})
        prev = conv
    return out


def _feedback(key, item):
    def deliver():
        from app.server import pending_feedback_lists
        pending_feedback_lists.setdefault(key, []).append(item)
    return deliver


def _queued(key, message, feedback_id):
    """Feedback as the WebSocket handler delivers it: onto the server's
    queue, from which the loop's monitor task moves it to the pending list."""
    def deliver():
        from app.server import get_feedback_queue
        get_feedback_queue(key).put_nowait(
            {"type": "tool_feedback", "message": message, "feedback_id": feedback_id})
    return deliver


def _scenarios():
    fb = "char-feedback"
    stop = "char-stop"
    intr = "char-interrupt"
    return {
        "text_only": dict(script=[_text("Hello.")]),
        "one_tool_then_text": dict(script=[_tool_round("t1", text="Looking."), _text("Done.")]),
        "two_tools_in_one_message": dict(script=[_tool_round("a1", "a2"), _text("Both read.")]),
        "three_tool_rounds": dict(script=[_tool_round("r1"), _tool_round("r2"),
                                          _tool_round("r3"), _text("Finished.")]),
        "empty_after_tool_is_nudged": dict(script=[_tool_round("t1"), EMPTY_CLEAN, _text("Answer.")]),
        "dropped_stream_after_tool_is_reissued": dict(
            script=[_tool_round("t1"), DROPPED, _text("Recovered.")]),
        "empty_first_completion": dict(script=[EMPTY_CLEAN, _text("Second try.")]),
        "max_tokens_text": dict(script=[_text("Partial answer that was cut", stop="max_tokens"),
                                        _text(" and its continuation.")]),
        "provider_missing": dict(script=[], provider_none=True),
        # 40-iteration budget: the 75% tier (iteration 30), then the absolute
        # 5 / 2 / 1 countdown, which owns the endgame (no 90% notice).
        "budget_notices_cap_40": dict(
            script=[_tool_round(f"b{i}") for i in range(39)] + [_text("Wrapped up.")],
            env={"ZIYA_MAX_TOOL_ITERATIONS": "40"}),
        # Budget exhausted while the model still asks for tools.
        "budget_exhausted_cap_3": dict(
            script=[_tool_round(f"x{i}") for i in range(5)],
            env={"ZIYA_MAX_TOOL_ITERATIONS": "3"}),
        # With a conversation id the first iteration measures the framework
        # baseline once (provider probe), then the turn proceeds as usual.
        "baseline_probe_with_conversation": dict(
            script=[_tool_round("t1"), _text("Measured.")],
            conversation_id="char-conv-baseline",
            env={"ZIYA_ENDPOINT": "bedrock", "ZIYA_MODEL": "sonnet3.7"}),
        "feedback_between_iterations": dict(
            script=[_tool_round("t1"), _tool_round("t2"), _text("Adjusted.")],
            feedback_key=fb,
            hooks={1: _feedback(fb, {"type": "feedback", "message": "use the other file",
                                     "feedback_id": "f-1"})}),
        "stop_directive_ends_turn": dict(
            script=[_tool_round("t1"), _tool_round("t2"), _text("never sent")],
            feedback_key=stop,
            hooks={1: _feedback(stop, {"type": "feedback", "message": "stop",
                                       "feedback_id": "f-2"})}),
        # Feedback present when the model ends its turn with text: delivered,
        # and the model is called again (pre-end drain).  The same item sat
        # pending through the mid-stream check, which leaves non-stop
        # feedback where it is.
        "pre_end_feedback_is_delivered": dict(
            script=[_long_text(), _text("Revised.")],
            feedback_key="char-pre-end",
            hooks={0: _feedback("char-pre-end", {"type": "feedback", "message": "also cover B",
                                                 "feedback_id": "f-3"})}),
        "interrupt_mid_stream": dict(
            script=[_long_text(), _text("never sent")],
            feedback_key="char-mid-int",
            hooks={0: _feedback("char-mid-int", {"type": "interrupt"})}),
        "stop_directive_mid_stream": dict(
            script=[_long_text(), _text("never sent")],
            feedback_key="char-mid-stop",
            hooks={0: _feedback("char-mid-stop", {"type": "feedback", "message": "stop",
                                                  "feedback_id": "f-4"})}),
        # Through the monitor task: queue -> pending list -> next drain.
        "feedback_through_the_monitor": dict(
            script=[_tool_round("t1"), _tool_round("t2"), _text("Adjusted.")],
            feedback_key="char-queue",
            hooks={1: _queued("char-queue", "narrow it down", "f-5")}),
        # The provider refuses after it has streamed text: the turn ends with
        # a refusal error and the partial answer is not continued.
        "refusal_after_text": dict(
            script=[[TextDelta(content="Here is the first part"), StreamEnd(stop_reason="refusal")],
                    _text("never sent")]),
        # A model call raises an error that is not retried.
        "model_call_raises_unrecoverable": dict(
            script=[[RuntimeError("backend exploded")], _text("never sent")]),
        # A model call raises a transient error: retried (4 s backoff).
        "model_call_raises_transient_then_answers": dict(
            script=[[RuntimeError("modelStreamErrorException: Model produced invalid sequence")],
                    _text("Answer after the retry.")]),
        # The model writes a shell denial as prose instead of calling a tool:
        # corrected and asked again.
        "fabricated_tool_output_is_corrected": dict(
            script=[_text("SECURITY BLOCK: command rm is not allowed"), _text("A real answer.")]),
        "fabricated_tool_output_three_times_ends": dict(
            script=[_text("SECURITY BLOCK: command rm is not allowed")] * 3 + [_text("never sent")]),
        # ^C while the model's cut-off reply is streaming: no further call.
        "cancel_before_the_next_model_call": dict(
            script=[_text("A reply that was cut", stop="max_tokens"), _text("never sent")],
            cancel_at_call=0),
        # ^C while the model is asking for a tool: the tool group that is
        # due runs, then the turn ends without another model call.
        "cancel_before_tools_run": dict(
            script=[_tool_round("t1"), _text("never sent")], cancel_at_call=0),
        # The API rejects a signed thinking block from earlier in the
        # conversation: the same request is sent again without it.  The
        # re-send is not an empty completion: the two empty replies that
        # follow still get the turn's two plain retries.
        "thinking_signature_error_is_resent_without_thinking": dict(
            script=[[ErrorEvent(message="Invalid `signature` in `thinking` block. The block "
                                        "is bound to a different conversation.")],
                    EMPTY_CLEAN, EMPTY_CLEAN, _text("Recovered.")],
            history=[{"role": "user", "content": [{"type": "text", "text": "Go"}]},
                     {"role": "assistant", "content": [
                         {"type": "thinking", "thinking": "plan", "signature": "sig"},
                         {"type": "text", "text": "Looking."}]},
                     {"role": "user", "content": [{"type": "text", "text": "keep at it"}]}]),
        # --- kinds of stream event (app/agents/turn_loop/stream*.py) ---
        # Visible thinking, then the signed block, then a tool call.  (The
        # scripted provider does not support passback, so the block is
        # collected and not echoed.)
        "thinking_then_a_tool_round": dict(
            script=[[ThinkingDelta(content="plan "), ThinkingDelta(content="more"),
                     ThinkingBlock(content="plan more", signature="SIG", index=0)]
                    + _tool_round("t1"), _text("Done.")]),
        # Flat reasoning (OpenAI-compatible backends) is not a content block.
        "reasoning_content_block_is_not_displayed": dict(
            script=[[ThinkingBlock(block_type="reasoning_content", content="because"),
                     TextDelta(content="Answer."), StreamEnd(stop_reason="end_turn")]]),
        # A heartbeat, a usage report and an event of no known kind around text.
        "heartbeat_usage_and_unknown_events": dict(
            script=[[ProcessingEvent(elapsed_seconds=1.0, phase="thinking"),
                     UsageEvent(input_tokens=5, output_tokens=2),
                     TextDelta(content="Hello "), object(), TextDelta(content="there."),
                     StreamEnd(stop_reason="end_turn")]]),
        # Tool-call arguments cut off mid-JSON: not run; the model is told.
        "tool_call_with_cut_off_json": dict(
            script=[_raw_tool_call("c1", '{"value": "x'), _text("Trying again.")]),
        # Arguments that look whole but do not parse.
        "tool_call_with_unparsable_json": dict(
            script=[_raw_tool_call("p1", '{"value": nope}'), _text("Fixed it.")]),
        # A shell call with arguments but no command.
        "shell_call_without_a_command": dict(
            script=[_raw_tool_call("s1", '{"cmd": "ls"}', name="run_shell_command"), _text("With command.")]),
        # Arguments wrapped in tool_input (a JSON string): unwrapped and run.
        "tool_input_wrapper_is_unwrapped": dict(
            script=[_raw_tool_call("w1", '{"tool_input": "{\\"value\\": \\"w1\\"}"}'), _text("Done.")]),
        # Two tool calls in one reply with the same id, their events
        # interleaved: the second is a duplicate and is not read.
        "duplicate_tool_call_is_not_run_twice": dict(
            script=[[ToolUseStart(id="d1", name=TOOL, index=0),
                     ToolUseStart(id="d1", name=TOOL, index=1),
                     ToolUseInput(partial_json='{"value": "first"}', index=0),
                     ToolUseInput(partial_json='{"value": "second"}', index=1),
                     ToolUseEnd(id="d1", name=TOOL, input={}, index=0),
                     ToolUseEnd(id="d1", name=TOOL, input={}, index=1),
                     StreamEnd(stop_reason="tool_use")], _text("Done.")]),
        # A tool that needs arguments, called with none.
        "tool_call_with_no_arguments": dict(
            script=[_raw_tool_call("n1", ""), _text("With arguments next time.")]),
        # The provider reports an error it will not retry, after some text
        # and before any.
        "error_event_after_text": dict(
            script=[[TextDelta(content="Partial "), ErrorEvent(message="backend refused the request")],
                    _text("never sent")]),
        "error_event_before_any_output": dict(
            script=[[ErrorEvent(message="backend refused the request")], _text("never sent")]),
        # A fenced block that opens and closes across text deltas.
        "fenced_block_across_deltas": dict(
            script=[[TextDelta(content="Here:\n```python\n"), TextDelta(content="x = 1\n"),
                     TextDelta(content="```\nDone."), StreamEnd(stop_reason="end_turn")]]),
        # Nothing after an error the provider will not retry is read.
        "events_after_an_error_are_not_read": dict(
            script=[[TextDelta(content="Partial "), ErrorEvent(message="backend refused the request"),
                     TextDelta(content="late text")], _text("never sent")]),
        # Nothing after the end of the message is read.
        "events_after_the_message_end_are_not_read": dict(
            script=[[TextDelta(content="Whole answer."), StreamEnd(stop_reason="end_turn"),
                     TextDelta(content=" late text")]]),
        # Reading stops at fabricated tool output; what follows it in the
        # same reply is not shown.
        "text_after_fabricated_output_is_not_read": dict(
            script=[[TextDelta(content="SECURITY BLOCK: command rm is not allowed"),
                     TextDelta(content=" and so I conclude"), StreamEnd(stop_reason="end_turn")],
                    _text("A real answer.")]),
        # Feedback arrives while the first of two tool calls of one reply runs:
        # the second is answered with a stub, and the feedback reaches the
        # next request after the tool results.
        "feedback_between_two_tool_calls": dict(
            script=[_tool_round("fbk1", "t2"), _text("Checked B.")]),
        # The reply starts repeating one sentence: the provider stream is
        # closed (so the tool call the model would have sent after the loop
        # never arrives), and the turn ends with a notice.
        "repetition_stop": dict(
            script=[[TextDelta(content="Intro line.\n")]
                    + [TextDelta(content="This sentence keeps coming back again. ")] * 12
                    + _tool_round("late"), _text("never sent")]),
        "interrupt_ends_turn": dict(
            script=[_tool_round("t1"), _tool_round("t2"), _text("never sent")],
            feedback_key=intr, hooks={1: _feedback(intr, {"type": "interrupt"})}),
    }


SCENARIOS = _scenarios()


def _load_golden():
    return json.loads(GOLDEN.read_text(encoding="utf-8")) if GOLDEN.exists() else {}


@pytest.mark.asyncio
@pytest.mark.parametrize("name", sorted(SCENARIOS))
async def test_loop_trace_matches_golden(name):
    trace = await _run(**SCENARIOS[name])
    golden = _load_golden()
    if UPDATE:
        golden[name] = trace
        GOLDEN.write_text(json.dumps(golden, indent=1, sort_keys=True, ensure_ascii=False) + "\n",
                          encoding="utf-8")
        return
    assert name in golden, f"no golden trace for {name}; run with ZIYA_UPDATE_STREAM_GOLDEN=1"
    want = golden[name]
    # Compare the cheap summary first so a failure names the surface.
    assert trace["model_calls"] == want["model_calls"]
    assert [e.get("type") for e in trace["events"]] == [e.get("type") for e in want["events"]]
    assert trace["events"] == want["events"]
    assert trace["sent"] == want["sent"]
    # Everything else a scenario records (e.g. the baseline probe).
    assert trace == want


def test_golden_covers_every_scenario_and_nothing_else():
    if UPDATE:
        pytest.skip("regenerating")
    assert sorted(_load_golden()) == sorted(SCENARIOS)


# --- Controls: the traces are not vacuous -----------------------------------

def _texts(trace):
    return "".join(e.get("content", "") for e in trace["events"] if e.get("type") == "text")


def _sent_text(trace):
    return json.dumps(trace["sent"], ensure_ascii=False)


def test_golden_shows_the_behaviours_each_scenario_is_named_for():
    if UPDATE:
        pytest.skip("regenerating")
    g = _load_golden()
    assert g["one_tool_then_text"]["model_calls"] == 2
    assert '"tool_result": "t1"' in _sent_text(g["one_tool_then_text"])
    assert "ok:a2" in _sent_text(g["two_tools_in_one_message"])
    assert g["provider_missing"]["model_calls"] == 0
    assert [e["type"] for e in g["provider_missing"]["events"]] == ["error", "stream_end"]
    b = _sent_text(g["budget_notices_cap_40"])
    for needle in ("used 75% of this cycle's iteration budget (30 of 40)",
                   "You have 5 iterations remaining", "only 2 iterations remaining",
                   "FINAL ITERATION"):
        assert needle in b, needle
    assert "used 90%" not in b          # the countdown owns the endgame
    # The notices go to the model only, never into the visible stream.
    assert "Iteration" not in _texts(g["budget_notices_cap_40"])
    assert g["budget_exhausted_cap_3"]["model_calls"] == 3
    assert g["budget_exhausted_cap_3"]["events"][-1] == {"type": "stream_end", "reason": "max_iterations"}
    assert "[User feedback]: use the other file" in _sent_text(g["feedback_between_iterations"])
    assert any(e["type"] == "feedback_delivered" and e.get("feedback_ids") == ["f-1"]
               for e in g["feedback_between_iterations"]["events"])
    assert "Stopping execution as requested" in _texts(g["stop_directive_ends_turn"])
    assert "never sent" not in _texts(g["stop_directive_ends_turn"])
    assert "User requested stop" in _texts(g["interrupt_ends_turn"])
    pe = g["pre_end_feedback_is_delivered"]
    assert pe["model_calls"] == 2 and "[User feedback]: also cover B" in _sent_text(pe)
    assert any(e.get("feedback_ids") == ["f-3"] for e in pe["events"])
    for name in ("interrupt_mid_stream", "stop_directive_mid_stream"):
        t = g[name]
        assert t["model_calls"] == 1
        # Cut inside the 60-delta reply: the stop came mid-stream, not at its end.
        assert "w10 " in _texts(t) and "w59 " not in _texts(t), name
        assert t["events"][-1]["type"] == "stream_end"
    assert "Stopping as requested" in _texts(g["stop_directive_mid_stream"])
    assert any(e["type"] == "error" for e in g["refusal_after_text"]["events"])
    assert g["refusal_after_text"]["model_calls"] == 1
    assert g["model_call_raises_unrecoverable"]["model_calls"] == 1
    assert "backend exploded" in json.dumps(g["model_call_raises_unrecoverable"]["events"])
    tr = g["model_call_raises_transient_then_answers"]
    assert tr["model_calls"] == 2 and "Answer after the retry." in _texts(tr)
    fab = g["fabricated_tool_output_is_corrected"]
    assert fab["model_calls"] == 2 and "Do NOT generate fake tool results" in _sent_text(fab)
    assert g["fabricated_tool_output_three_times_ends"]["model_calls"] == 3
    assert "repeatedly fabricated tool output" in _texts(g["fabricated_tool_output_three_times_ends"])
    assert g["cancel_before_the_next_model_call"]["model_calls"] == 1
    cb = g["cancel_before_tools_run"]
    assert cb["model_calls"] == 1 and not any(e["type"] == "iteration_continue" for e in cb["events"])
    sig = g["thinking_signature_error_is_resent_without_thinking"]
    assert sig["model_calls"] == 4 and "Recovered." in _texts(sig)
    assert '"type": "thinking"' in json.dumps(sig["sent"][0]) and \
        '"type": "thinking"' not in json.dumps(sig["sent"][1])
    th = g["thinking_then_a_tool_round"]
    assert [e.get("content") for e in th["events"] if e["type"] == "thinking"][:2] == ["plan ", "more"]
    assert th["model_calls"] == 2
    assert "because" not in _texts(g["reasoning_content_block_is_not_displayed"])
    hb = g["heartbeat_usage_and_unknown_events"]
    assert any(e["type"] == "processing" for e in hb["events"]) and _texts(hb) == "Hello there."
    for name in ("tool_call_with_cut_off_json", "tool_call_with_no_arguments"):
        assert g[name]["model_calls"] == 2, name
        assert "TOOL CALL FAILED" in _sent_text(g[name]) and "ok:" not in _sent_text(g[name]), name
    for name in ("error_event_after_text", "error_event_before_any_output"):
        assert g[name]["model_calls"] == 1 and any(e["type"] == "error" for e in g[name]["events"]), name
    assert "x = 1" in _texts(g["fenced_block_across_deltas"])
    assert "JSON PARSE ERROR" in _sent_text(g["tool_call_with_unparsable_json"])
    assert "MISSING 'command' PARAMETER" in _sent_text(g["shell_call_without_a_command"])
    assert "ok:w1" in _sent_text(g["tool_input_wrapper_is_unwrapped"])
    dup = _sent_text(g["duplicate_tool_call_is_not_run_twice"])
    assert dup.count("ok:d1") == 1 and '"first"' in dup and '"second"' not in dup
    assert "late text" not in _texts(g["events_after_the_message_end_are_not_read"])
    assert "late text" not in _texts(g["events_after_an_error_are_not_read"])
    fa = g["text_after_fabricated_output_is_not_read"]
    assert "and so I conclude" not in _texts(fa) + _sent_text(fa) and fa["model_calls"] == 2
    fb2 = g["feedback_between_two_tool_calls"]
    from app.tool_batch import FEEDBACK_SKIP_MESSAGE
    assert fb2["model_calls"] == 2
    sent2 = _sent_text(fb2)
    assert "ok:fbk1" in sent2 and "ok:t2" not in sent2
    assert json.dumps(FEEDBACK_SKIP_MESSAGE)[1:40] in sent2
    assert "check B instead" in sent2
    assert any(e.get("feedback_ids") == ["f-mid"] for e in fb2["events"])
    rp = g["repetition_stop"]
    assert rp["model_calls"] == 1 and not any(e["type"] == "tool_start" for e in rp["events"])
    assert _texts(rp).count("This sentence keeps coming back again.") < 12
    assert "began repeating" in _texts(rp)
    assert rp["events"][-1]["type"] == "stream_end"
    q = g["feedback_through_the_monitor"]
    assert "[User feedback]: narrow it down" in _sent_text(q)
    assert any(e.get("feedback_ids") == ["f-5"] for e in q["events"])
