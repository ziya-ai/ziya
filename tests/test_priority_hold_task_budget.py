"""A Task block's time budget does not run while the block waits at the
priority gate (app/utils/priority_hold.py).

A hold makes every other task wait before its next model call.  The budget
(``scope.time_budget_secs``) is a wall-clock deadline, so without this a
task held for longer than its budget was cut off, given a closing turn with
its tools withheld, and recorded as having exhausted a budget it never got
to spend.  ``task_executor._pull_until`` moves the deadline out by the time
that stream spent at the gate, and by nothing else.

Same harness as test_task_time_budget_hard_deadline.py.  The fake stream
waits at the real gate the way the model loop does, under the block's own
feedback key.
"""
import asyncio
import time
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from app.agents import task_executor
from app.models.task_card import Block, TaskScope
from app.utils import priority_hold as ph

RUN = "run-ph"
DONE = ' Done.\n<self_assessment objective_met="true" rationale="r" />'
CLOSING_OK = ('Findings: X holds.\n'
              '<self_assessment objective_met="true" rationale="wrote what I had" />')


@pytest.fixture(autouse=True)
def _clean(monkeypatch):
    ph._reset_for_tests()
    monkeypatch.setattr(ph, "POLL_SECONDS", 0.01)
    yield
    ph._reset_for_tests()


def _task(budget: int) -> Block:
    return Block(block_type="task", id="task-ph", name="T", instructions="do it",
                 scope=TaskScope(time_budget_secs=budget))


def _fake_executor(work_after: float = 0.0):
    """The first stream waits at the priority gate, then works for
    ``work_after`` seconds; the second is the closing turn."""
    calls = []

    class _Fake:
        def __init__(self, *a, **k):
            pass

        async def stream_with_tools(self, messages, tools=None, **kwargs):
            calls.append((list(messages), kwargs))
            if len(calls) == 1:
                yield {"type": "text", "content": "Started."}
                # What the model loop does at the top of each iteration.
                async for ev in ph.wait(kwargs["conversation_id"], key=kwargs["feedback_key"]):
                    yield ev
                if work_after:
                    await asyncio.sleep(work_after)
                yield {"type": "text", "content": DONE}
                yield {"type": "stream_end"}
                return
            yield {"type": "text", "content": CLOSING_OK}
            yield {"type": "stream_end"}
    return _Fake, calls


def _tools():
    return [SimpleNamespace(name="run_shell_command", description="", input_schema={}),
            SimpleNamespace(name="emit_artifact", description="", input_schema={})]


async def _run(block, fake):
    async def _push(run_id, event):
        pass

    patches = [
        patch("app.streaming_tool_executor.StreamingToolExecutor", fake),
        patch("app.agents.models.ModelManager.get_state",
              return_value={"aws_region": "us-east-1", "aws_profile": "x",
                            "current_model": "fake"}),
        patch("app.mcp.enhanced_tools.create_secure_mcp_tools", return_value=_tools()),
        patch("app.agents.task_run_stream_relay.safe_push", _push),
        patch.object(task_executor, "time_budget_grace_secs", lambda b: 2),
    ]
    for p in patches:
        p.start()
    try:
        t0 = time.time()
        artifact = await asyncio.wait_for(
            task_executor.execute_task_block(block, run_id=RUN), timeout=60)
        return artifact, time.time() - t0
    finally:
        for p in patches:
            p.stop()


async def _release_after(seconds: float):
    """Release the hold ``seconds`` after a stream reaches the gate.  Timed
    from the gate, not from now: the first run of the harness spends
    seconds importing before the stream starts."""
    while not ph.status()["waiting"]:
        await asyncio.sleep(0.01)
    await asyncio.sleep(seconds)
    ph.release()


async def _run_held(block, fake, held_for: float):
    ph.claim("conv-owner")
    releaser = asyncio.ensure_future(_release_after(held_for))
    try:
        return await _run(block, fake)
    finally:
        releaser.cancel()


async def test_time_at_the_priority_gate_is_not_charged_to_the_budget():
    """Budget 1 s, held for 2.5 s: the task finishes its own stream."""
    fake, calls = _fake_executor()
    artifact, elapsed = await _run_held(_task(1), fake, held_for=2.5)
    assert elapsed >= 2.5, "the fake never waited at the gate"
    assert len(calls) == 1, "the wait was charged to the budget: a closing turn ran"
    assert not any("time_budget" in d for d in artifact.decisions)
    assert not artifact.failed
    assert "Done." in artifact.summary


async def test_work_after_the_wait_is_still_bounded_by_the_budget():
    """Held for 1 s, then 30 s of work on a 1 s budget: cut off about a
    second after the hold ends, not never."""
    fake, calls = _fake_executor(work_after=30.0)
    artifact, elapsed = await _run_held(_task(1), fake, held_for=1.0)
    # 1 s at the gate plus the 1 s budget, less a timer's rounding.
    assert 1.9 <= elapsed < 10, f"the budget did not bound the work after the wait ({elapsed:.2f}s)"
    assert len(calls) == 2, "exactly one closing turn"
    assert any("time_budget: 1s exhausted" in d for d in artifact.decisions)
    assert "Findings: X holds" in artifact.summary


async def test_with_no_hold_the_budget_is_what_it_was():
    """Positive control for the two above: no hold, 30 s of work, 1 s budget."""
    fake, calls = _fake_executor(work_after=30.0)
    artifact, elapsed = await _run(_task(1), fake)
    assert elapsed < 10 and len(calls) == 2
    assert any("time_budget: 1s exhausted" in d for d in artifact.decisions)
