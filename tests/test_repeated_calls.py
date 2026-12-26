"""A turn that keeps making the same tool call and getting the same answer is
noted, warned, then ended (app/utils/repeated_calls.py).

Motivating run 12787dc2 (2026-12-25): one task ran the identical
``slice_q.py ... impact/test.csv`` command 375 times in one turn, getting one
of two answers each time, for $132 and no result.  These tests drive the
policy, the real turn loop (scripted provider of
tests/test_stream_loop_characterization.py) and the Task Card verdict.
"""
import json

import pytest

from app.providers.base import StreamEnd, ToolUseEnd, ToolUseInput, ToolUseStart
from app.utils import repeated_calls as rc
from tests.test_stream_loop_characterization import TOOL, _run, _text

SHELL = "mcp_run_shell_command"
CMD = {"command": "python3 slice_q.py impact/test.csv STEPMIN=1"}


def _feed(tracker, results, name=SHELL, args=CMD):
    return [tracker.observe([(name, args, r)]) for r in results]


# -- the policy ----------------------------------------------------------------------

def test_same_call_same_result_is_noted_warned_then_stopped():
    verdicts = _feed(rc.RepeatedCallTracker(), ["ERR row limit"] * 11)
    notes = [(i + 1, n) for i, v in enumerate(verdicts) for n in v.notes]
    # Call 1 is new; calls 2.. repeat it.  Stale 3 = call 4, 6 = call 7, 10 = call 11.
    assert [i for i, _ in notes] == [4, 7]
    assert "4 times" in notes[0][1] and "Stop repeating" in notes[1][1]
    assert [i + 1 for i, v in enumerate(verdicts) if v.stop] == [11]
    assert verdicts[-1].stop == {"tool": "run_shell_command", "calls": 11, "stale": 10,
                                 "label": "run_shell_command: " + CMD["command"]}


def test_the_impact_shape_two_alternating_answers_is_stopped():
    answers = ["ERR Code: 158 limit for rows exceeded", "1 rows 0.0 s"] * 6
    verdicts = _feed(rc.RepeatedCallTracker(), answers)
    assert [i + 1 for i, v in enumerate(verdicts) if v.stop] == [12]


def test_a_rerun_that_returns_something_new_each_time_is_never_counted():
    verdicts = _feed(rc.RepeatedCallTracker(), [f"{n} failed" for n in range(40, 0, -1)])
    assert not any(v.notes or v.stop for v in verdicts)


def test_different_arguments_are_different_calls():
    t = rc.RepeatedCallTracker()
    vs = [t.observe([(SHELL, {"command": f"cat f{i}"}, "same")]) for i in range(30)]
    assert not any(v.notes or v.stop for v in vs)


def test_waiting_tools_are_exempt():
    vs = _feed(rc.RepeatedCallTracker(), ["still running"] * 30, name="job_wait",
               args={"job_id": "j1"})
    assert not any(v.notes or v.stop for v in vs)
    # ...and the same shape with a non-waiting tool is stopped (positive control).
    vs = _feed(rc.RepeatedCallTracker(), ["still running"] * 30, name="job_status",
               args={"job_id": "j1"})
    assert any(v.stop for v in vs)


def test_durations_do_not_make_a_result_new():
    a, b = rc.result_fingerprint("3 passed in 1.24s"), rc.result_fingerprint("3 passed in 0.98s")
    assert a == b
    assert rc.result_fingerprint("3 passed in 1s") != rc.result_fingerprint("2 passed in 1s")


# -- the turn loop ---------------------------------------------------------------------

def _same_call_round(tid):
    args = {"value": "same"}
    return [ToolUseStart(id=tid, name=TOOL, index=0),
            ToolUseInput(partial_json=json.dumps(args), index=0),
            ToolUseEnd(id=tid, name=TOOL, input=args, index=0),
            StreamEnd(stop_reason="tool_use")]


def _tool_returning(result_for):
    async def execute(ctx):
        yield {"type": "tool_start", "tool_name": ctx.actual_tool_name, "tool_id": ctx.tool_id}
        yield {"type": "_tool_result", "tool_id": ctx.tool_id, "tool_name": ctx.tool_name,
               "result": result_for(ctx.tool_id)}
    return execute


@pytest.mark.asyncio
async def test_the_loop_ends_the_turn_before_the_twelfth_model_call():
    script = [_same_call_round(f"t{i}") for i in range(15)] + [_text("never reached")]
    trace, provider, events, _ex = await _run(
        script, raw=True, tool_executor=_tool_returning(lambda tid: "ERR row limit"))
    assert trace["model_calls"] == 11
    ends = [e for e in events if e.get("type") == "stream_end"]
    assert ends and ends[-1]["reason"] == rc.STOP_REASON
    assert ends[-1]["detail"]["stale"] == 10
    shown = "".join(e.get("content", "") for e in events if e.get("type") == "text")
    assert "Stopped this turn" in shown
    # The model was told first: the note after the 4th call, the warning after the 7th.
    sent = [json.dumps(c) for c in provider.calls]
    assert "exact tool call 4 times" in sent[4] and "exact tool call" not in sent[3]
    assert "Stop repeating" in sent[7] and "Stop repeating" not in sent[6]


@pytest.mark.asyncio
async def test_the_loop_leaves_a_repeat_that_learns_something_alone():
    script = [_same_call_round(f"t{i}") for i in range(15)] + [_text("Done.")]
    trace, provider, events, _ex = await _run(
        script, raw=True, tool_executor=_tool_returning(lambda tid: "result " + tid))
    assert trace["model_calls"] == 16
    assert not any(e.get("reason") == rc.STOP_REASON for e in events)
    assert "exact tool call" not in json.dumps(provider.calls)


# -- the Task Card verdict --------------------------------------------------------------

def _stopping_executor():
    calls = []

    class _Fake:
        def __init__(self, *a, **k):
            pass

        async def stream_with_tools(self, messages, tools=None, **kwargs):
            calls.append(messages)
            yield {"type": "text", "content": "Trying the query again."}
            yield {"type": "text", "content": rc.stop_text("run_shell_command: q", 11, 10)}
            yield {"type": "stream_end", "reason": rc.STOP_REASON,
                   "detail": {"tool": "run_shell_command", "label": "run_shell_command: q",
                              "calls": 11, "stale": 10}}
    return _Fake, calls


@pytest.mark.asyncio
async def test_a_task_ended_for_repeating_itself_is_recorded_as_failed():
    from tests.test_task_time_budget import _finished, _run as _run_task, _task
    fake, calls = _stopping_executor()
    artifact, events, _t = await _run_task(_task(), fake)
    assert len(calls) == 1
    assert artifact.signature == rc.FAILURE_SIGNATURE
    assert _finished(events)["failure_signature"] == rc.FAILURE_SIGNATURE
    assert any(d.startswith("repeated_calls: stopped after 11 runs") for d in artifact.decisions)


@pytest.mark.asyncio
async def test_a_task_whose_stream_ends_normally_is_not_marked_repeated():
    from tests.test_task_time_budget import _run as _run_task, _task

    class _Fake:
        def __init__(self, *a, **k):
            pass

        async def stream_with_tools(self, messages, tools=None, **kwargs):
            yield {"type": "text", "content": 'Done.\n<self_assessment objective_met="true" rationale="r" />'}
            yield {"type": "stream_end"}
    artifact, _events, _t = await _run_task(_task(), _Fake)
    assert artifact.signature != rc.FAILURE_SIGNATURE
    assert not any(d.startswith("repeated_calls") for d in artifact.decisions)
