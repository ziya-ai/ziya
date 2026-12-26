"""
Tests for DeepSeek R1 thinking/reasoning content streaming.

Thinking is its own chunk type, never part of the text stream (it used to
be wrapped in <thinking-data> tags inside the text, which put the model's
chain of thought into the assistant turn that later iterations re-read).

Verifies that:
1. ThinkingDelta events are streamed as ``{'type': 'thinking', 'content': ...}``
   chunks and the text stream carries no thinking and no tags
2. A ``{'type': 'thinking', 'done': True}`` chunk closes the block when text
   content starts
3. The same closing chunk is emitted at message_stop if no text follows
4. A thinking-only response is not treated as empty
5. The thinking state is passed through the message_stop handler
"""

import asyncio
import json
import time
from dataclasses import dataclass
from typing import Any, Dict, List
from unittest.mock import AsyncMock, MagicMock, patch

import pytest


# ---------------------------------------------------------------------------
# Minimal mocks for the streaming loop
# ---------------------------------------------------------------------------

class _FakeProvider:
    """Minimal provider mock that yields configurable events."""

    provider_name = "test_openai_bedrock"

    def __init__(self, events):
        self._events = events
        self.calls = 0

    async def stream_response(self, *args, **kwargs):
        self.calls += 1
        for ev in self._events:
            yield ev

    def supports_feature(self, name):
        return False

    def build_assistant_message(self, text, tool_uses, **kw):
        return {"role": "assistant", "content": text}

    def build_tool_result_message(self, results):
        return {"role": "user", "content": "ok"}


def _make_executor(events, model_config=None):
    """Create a minimal StreamingToolExecutor wired to a fake provider."""
    from app.streaming_tool_executor import StreamingToolExecutor

    with patch.object(StreamingToolExecutor, '__init__', lambda self, **kw: None):
        exe = StreamingToolExecutor.__new__(StreamingToolExecutor)
        exe.provider = _FakeProvider(events)
        exe.model_id = "us.deepseek.r1-v1:0"
        exe.model_config = model_config or {
            "family": "deepseek",
            "supports_thinking": True,
            "supports_assistant_prefill": False,
            "max_output_tokens": 8192,
        }
        exe.bedrock = None
        # Read by the usage-ledger hook at the top of each iteration.
        exe.endpoint = "bedrock"
        exe.region = "us-east-1"
        return exe


def _collect_events(events_list):
    """Collect text content from yielded events."""
    text_parts = []
    for ev in events_list:
        if ev.get("type") == "text":
            text_parts.append(ev.get("content", ""))
    return "".join(text_parts)


def _thinking(events_list):
    """The thinking shown: (content of the thinking chunks, how many closed a block)."""
    chunks = [ev for ev in events_list if ev.get("type") == "thinking"]
    return ("".join(ev.get("content", "") for ev in chunks),
            sum(1 for ev in chunks if ev.get("done")))


def _assert_turn_completed(events_list):
    """The turn ran to its end: without this, a loop that died after the
    first chunks would satisfy every assertion about them."""
    assert not [ev for ev in events_list if ev.get("type") == "error"], events_list
    assert events_list[-1].get("type") == "stream_end", events_list[-1]


# ---------------------------------------------------------------------------
# Tests
# ---------------------------------------------------------------------------

class TestR1ThinkingStreaming:
    """Verify thinking_delta events are streamed as <thinking-data> blocks."""

    @pytest.mark.asyncio
    async def test_thinking_then_text_wraps_in_tags(self):
        """Thinking followed by text should produce <thinking-data>...</thinking-data>."""
        from app.providers.base import ThinkingDelta, TextDelta, StreamEnd

        events = [
            ThinkingDelta(content="Let me reason about this."),
            ThinkingDelta(content=" Step 2 of reasoning."),
            TextDelta(content="The answer is 42."),
            StreamEnd(stop_reason="end_turn"),
        ]

        exe = _make_executor(events)

        # Patch tool loading to return no tools
        with patch.object(exe, '_load_and_prepare_tools',
                          return_value=([], [], set(), set(), set())):
            collected = []
            async for ev in exe.stream_with_tools(
                [{"role": "user", "content": "test"}],
                conversation_id="test-conv",
            ):
                collected.append(ev)

        _assert_turn_completed(collected)
        thinking, closed = _thinking(collected)
        assert thinking == "Let me reason about this. Step 2 of reasoning."
        assert closed == 1, "the thinking block was not closed exactly once"
        # The answer is the whole text stream: no thinking, no tags.
        assert _collect_events(collected) == "The answer is 42."

    @pytest.mark.asyncio
    async def test_thinking_only_response_not_empty(self):
        """When R1 emits only reasoning and no text, response should not be empty."""
        from app.providers.base import ThinkingDelta, StreamEnd

        events = [
            ThinkingDelta(content="I need to think about this carefully."),
            ThinkingDelta(content=" After consideration, the answer is clear."),
            StreamEnd(stop_reason="end_turn"),
        ]

        exe = _make_executor(events)

        with patch.object(exe, '_load_and_prepare_tools',
                          return_value=([], [], set(), set(), set())):
            collected = []
            async for ev in exe.stream_with_tools(
                [{"role": "user", "content": "test"}],
                conversation_id="test-conv-2",
            ):
                collected.append(ev)

        _assert_turn_completed(collected)
        thinking, closed = _thinking(collected)
        # Must have content, not just heartbeat→done: the reasoning reached
        # the stream as thinking chunks.
        assert "think about this carefully" in thinking
        assert "the answer is clear" in thinking
        # With no answer text the call counts as an empty completion and is
        # re-issued (_decide_no_tool_outcome), so the reasoning may be shown
        # once per model call.  Each block shown is closed, by message_stop.
        one = "I need to think about this carefully. After consideration, the answer is clear."
        assert thinking == one * exe.provider.calls
        assert closed == exe.provider.calls
        assert _collect_events(collected) == ""

    @pytest.mark.asyncio
    async def test_closing_tag_before_text_content(self):
        """The </thinking-data> tag should appear before the regular text."""
        from app.providers.base import ThinkingDelta, TextDelta, StreamEnd

        events = [
            ThinkingDelta(content="Reasoning here."),
            TextDelta(content="Final answer."),
            StreamEnd(stop_reason="end_turn"),
        ]

        exe = _make_executor(events)

        with patch.object(exe, '_load_and_prepare_tools',
                          return_value=([], [], set(), set(), set())):
            collected = []
            async for ev in exe.stream_with_tools(
                [{"role": "user", "content": "test"}],
                conversation_id="test-conv-3",
            ):
                collected.append(ev)

        _assert_turn_completed(collected)
        kinds = [(ev.get("type"), bool(ev.get("done"))) for ev in collected]
        close_pos = kinds.index(("thinking", True))
        answer_pos = next(i for i, ev in enumerate(collected)
                          if ev.get("type") == "text" and "Final answer." in ev.get("content", ""))
        assert close_pos < answer_pos, (
            f"Closing chunk at {close_pos} should be before answer at {answer_pos}"
        )

    @pytest.mark.asyncio
    async def test_no_thinking_no_tags(self):
        """Normal text-only response should not contain thinking tags."""
        from app.providers.base import TextDelta, StreamEnd

        events = [
            TextDelta(content="Just a normal response."),
            StreamEnd(stop_reason="end_turn"),
        ]

        exe = _make_executor(events)

        with patch.object(exe, '_load_and_prepare_tools',
                          return_value=([], [], set(), set(), set())):
            collected = []
            async for ev in exe.stream_with_tools(
                [{"role": "user", "content": "hello"}],
                conversation_id="test-conv-4",
            ):
                collected.append(ev)

        full_text = _collect_events(collected)
        assert "<thinking-data>" not in full_text
        assert "</thinking-data>" not in full_text
        assert "normal response" in full_text
        assert _thinking(collected) == ("", 0)
        _assert_turn_completed(collected)


class TestMessageStopThinkingTag:
    """Verify message_stop_handler closes unclosed thinking tags."""

    @pytest.mark.asyncio
    async def test_unclosed_thinking_tag_closed_at_message_stop(self):
        """If thinking tag was opened but never closed, message_stop should close it."""
        from app.message_stop_handler import handle_message_stop, MessageStopState
        from app.streaming_tool_executor import IterationUsage

        state = MessageStopState(
            assistant_text="<thinking-data>Some reasoning",
            thinking_tag_opened=True,
        )
        chunk = {"type": "message_stop", "stop_reason": "end_turn"}

        executor = MagicMock()
        executor._content_optimizer = MagicMock()
        executor._content_optimizer.flush_remaining.return_value = ""
        executor._block_opening_buffer = ""
        executor._update_code_block_tracker = MagicMock()
        executor._continue_incomplete_code_block = AsyncMock()
        executor.model_config = {}

        events = []
        async for ev in handle_message_stop(
            executor=executor,
            state=state,
            chunk=chunk,
            code_block_tracker={"in_block": False, "block_type": None},
            conversation=[],
            system_content=None,
            mcp_manager=MagicMock(),
            iteration_start_time=time.time(),
            conversation_id="test",
            iteration_usage=IterationUsage(),
            iteration=0,
            track_yield=lambda x: x,
        ):
            events.append(ev)

        # The block is closed by a discrete chunk, not a literal tag in the text
        assert [e for e in events if e.get("type") == "thinking"][0].get("done") is True
        assert len([e for e in events if e.get("type") == "thinking"]) == 1
        all_text = "".join(e.get("content", "") for e in events if e.get("type") == "text")
        assert "</thinking-data>" not in all_text
        # State should be updated
        assert not state.thinking_tag_opened

    @pytest.mark.asyncio
    async def test_closed_thinking_tag_not_duplicated(self):
        """If thinking tag was already closed, message_stop should not add another."""
        from app.message_stop_handler import handle_message_stop, MessageStopState
        from app.streaming_tool_executor import IterationUsage

        state = MessageStopState(
            assistant_text="<thinking-data>Reasoning</thinking-data>\n\nAnswer.",
            thinking_tag_opened=False,  # Already closed
        )
        chunk = {"type": "message_stop", "stop_reason": "end_turn"}

        executor = MagicMock()
        executor._content_optimizer = MagicMock()
        executor._content_optimizer.flush_remaining.return_value = ""
        executor._block_opening_buffer = ""
        executor._update_code_block_tracker = MagicMock()
        executor._continue_incomplete_code_block = AsyncMock()
        executor.model_config = {}

        events = []
        async for ev in handle_message_stop(
            executor=executor,
            state=state,
            chunk=chunk,
            code_block_tracker={"in_block": False, "block_type": None},
            conversation=[],
            system_content=None,
            mcp_manager=MagicMock(),
            iteration_start_time=time.time(),
            conversation_id="test",
            iteration_usage=IterationUsage(),
            iteration=0,
            track_yield=lambda x: x,
        ):
            events.append(ev)

        # Should not have emitted another closing chunk, or a closing tag
        assert [e for e in events if e.get("type") == "thinking"] == []
        assert not any("</thinking-data>" in e.get("content", "")
                       for e in events if e.get("type") == "text")
        # The handler ran to its end.
        assert state.last_stop_reason == "end_turn"
