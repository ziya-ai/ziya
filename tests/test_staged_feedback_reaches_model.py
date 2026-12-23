"""Feedback caught at a tool boundary must reach the model in the same turn.

Reported 2026-12-21: the chat showed "Feedback received: <text>", the tool
call was skipped with "Tool execution skipped: user provided real-time
feedback that takes priority", and the model's next thought was that it had
been told feedback existed but could not see it.

The tool boundary (app/tool_execution.py) stages the drained feedback on the
call's context, as text (``deferred_feedback``) and as items
(``deferred_feedback_items``).  ``run_tool_batch`` carries both out on its
``BatchOutcome``.  The executor has to move BOTH into its own lists: the text
list is what the end-of-iteration injection appends to the conversation, the
item list is what it acks.  The change that added the items replaced the line
that copied the text, so nothing was injected and nothing was acked.

These tests drive the real ``stream_with_tools`` loop with a scripted
provider and assert on what the model was SENT on its next call.
"""
import json
import os
from unittest.mock import AsyncMock, patch

import pytest
from pydantic import BaseModel

os.environ.setdefault("ZIYA_TESTING", "1")

import app.server as server  # noqa: E402
from app.mcp.enhanced_tools import DirectMCPTool  # noqa: E402
from app.mcp.manager import MCPManager  # noqa: E402
from app.mcp.tools.base import BaseMCPTool  # noqa: E402
from app.providers.base import StreamEnd, TextDelta, ToolUseEnd, ToolUseInput, ToolUseStart  # noqa: E402
from tests.test_await_diff_apply import _Provider, _make_executor  # noqa: E402

CONV = "conv-staged-feedback"
TOOL = "handoff_write"          # a builtin that is not read-only: never started early
FEEDBACK = "it happens on other hosts, this is just a ziya build host."
INJECTED = f"[User feedback during tool execution]: {FEEDBACK}"
SKIPPED = "Tool execution skipped: user provided real-time feedback"
FINAL = [TextDelta(content="Understood."), StreamEnd(stop_reason="end_turn")]


class _Args(BaseModel):
    document: str = "x"


class _Tool(BaseMCPTool):
    name: str = TOOL
    description: str = "fake"
    InputSchema = _Args
    calls: list = []
    on_execute: object = None

    async def execute(self, **kwargs):
        self.calls.append(dict(kwargs))
        if self.on_execute:
            self.on_execute()
        return {"ok": True, "marker": "tool-really-ran"}


def _send_feedback():
    """What the feedback monitor does with a message from the browser."""
    server.pending_feedback_lists.setdefault(CONV, []).append(
        {"type": "feedback", "message": FEEDBACK, "feedback_id": "fb-1"})


class _WhileStreaming:
    """A model response during which the user sends feedback: the message is
    pending when the response's tool call reaches its pre-execution check."""

    def __init__(self, events):
        self.events = events

    def __iter__(self):
        _send_feedback()
        yield from self.events


def _tool_call(tid):
    args = {"document": "x"}
    return [ToolUseStart(id=tid, name=TOOL, index=0),
            ToolUseInput(partial_json=json.dumps(args), index=0),
            ToolUseEnd(id=tid, name=TOOL, input=args, index=0),
            StreamEnd(stop_reason="tool_use")]


def _manager():
    mgr = MCPManager.__new__(MCPManager)
    mgr._turn_tool_counts = {}
    mgr._recent_tool_calls = {}
    mgr._loop_detection_window = 60
    mgr._max_recent_calls = 10
    mgr.is_initialized = True
    mgr.clients = {}
    return mgr


async def _run(script, tool):
    provider = _Provider(script)
    ex = _make_executor(provider)
    ex._load_and_prepare_tools = AsyncMock(return_value=(
        [DirectMCPTool(tool)], [{"name": TOOL}], {TOOL}, set(), set()))
    events = []
    with patch("app.mcp.manager.get_mcp_manager", return_value=_manager()), \
         patch("app.streaming_tool_executor.StreamingToolExecutor._FEEDBACK_GRACE_SECONDS", 0,
               create=True):
        async for ev in ex.stream_with_tools(messages=[{"role": "user", "content": "Go"}],
                                             tools=[], conversation_id=CONV, project_root="/tmp",
                                             hold_for_diff_apply=False):
            events.append(ev)
            if len(events) > 400:
                break
    return provider, events


@pytest.fixture(autouse=True)
def _clean():
    server.pending_feedback_lists.pop(CONV, None)
    yield
    server.pending_feedback_lists.pop(CONV, None)


def _sent(provider, call):
    assert len(provider.calls) > call, (
        f"harness: the model was called {len(provider.calls)} time(s); the turn ended before "
        "it was asked again")
    return json.dumps(provider.calls[call], default=str)


def _acks(events):
    return [e for e in events if e.get("type") == "feedback_delivered"]


@pytest.mark.asyncio
async def test_feedback_that_skips_a_tool_call_is_in_the_models_next_request():
    """The reported case: feedback pending when the call is about to run."""
    tool = _Tool()
    tool.calls = []
    provider, events = await _run([_WhileStreaming(_tool_call("t1")), FINAL], tool)

    shown = "".join(e.get("content", "") for e in events if e.get("type") == "text")
    assert f"**Feedback received:** {FEEDBACK}" in shown, "harness: the skip path did not run"
    assert tool.calls == [], "the call ran although feedback arrived before it"

    sent = _sent(provider, 1)
    assert SKIPPED in sent, "harness: the skipped call's stub result was not sent"
    assert INJECTED in sent, (
        "the model was told its call was skipped for user feedback and was not given the "
        "feedback")
    assert sent.index(SKIPPED) < sent.index(INJECTED), (
        "the feedback is sent before the tool result it follows")
    assert sent.count(INJECTED) == 1

    acks = _acks(events)
    assert [a.get("feedback_ids") for a in acks] == [["fb-1"]], (
        f"the sender is told of delivery exactly once, by id: {acks}")


@pytest.mark.asyncio
async def test_feedback_sent_while_a_tool_runs_is_in_the_models_next_request():
    """The other tool-boundary drain: after the call returns."""
    tool = _Tool()
    tool.calls = []
    tool.on_execute = _send_feedback
    provider, events = await _run([_tool_call("t1"), FINAL], tool)

    assert len(tool.calls) == 1, "harness: the tool did not run"
    sent = _sent(provider, 1)
    assert "tool-really-ran" in sent, "harness: the tool's result was not sent"
    assert INJECTED in sent, "feedback sent while the tool ran never reached the model"
    assert sent.index("tool-really-ran") < sent.index(INJECTED)
    assert sent.count(INJECTED) == 1
    assert [a.get("feedback_ids") for a in _acks(events)] == [["fb-1"]]


@pytest.mark.asyncio
async def test_staged_feedback_is_injected_and_acked_once_over_a_longer_turn():
    """Nothing staged in one iteration is left behind to be acked again, or
    injected again, in the next."""
    tool = _Tool()
    tool.calls = []
    provider, events = await _run(
        [_WhileStreaming(_tool_call("t1")), _tool_call("t2"), FINAL], tool)

    assert len(tool.calls) == 1, "t1 is skipped, t2 runs"
    last = _sent(provider, 2)
    assert last.count(INJECTED) == 1
    assert len(_acks(events)) == 1, f"one message, one ack: {_acks(events)}"
