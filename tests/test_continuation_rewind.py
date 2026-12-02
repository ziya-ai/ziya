"""A continuation rewind must remove the cut-off line and nothing else.

``rewind_line`` counts lines of the executor's ``assistant_text``, which is
reset every model iteration and holds no tool blocks or thinking markers.
A consumer holds the whole turn.  Cutting the whole turn at an
iteration-relative line number deleted everything after the first few
lines whenever the cut-off came after a tool call (found 2026-11-20 while
adding thinking markers to server-saved turns).

Both real emitters are driven here and their event is applied to a
consumer that already holds an earlier iteration and a tool block, the way
the browser, stream_chunks and TurnAssembler do.
"""
import time

import pytest

from app.utils.continuation_rewind import apply_rewind, dropped_tail
from tests.test_message_stop import FakeIterationUsage, _collect, _identity
from tests.test_message_stop import _make_executor as _stop_executor

# What a consumer holds before the iteration that gets cut off.
EARLIER = (
    "First I will look at the file.\n\n"
    "````tool:mcp_run_shell_command|Shell: ls|bash\n$ ls\na.py\nb.py\nc.py\n````\n\n"
    "\n\n\u27e8THINKING:abc123:0\u27e9\n\n"
)


# ── the helper ────────────────────────────────────────────────────────────

class TestApplyRewind:
    def test_drop_tail_is_removed_from_the_end_only(self):
        content = EARLIER + "```diff\n+whole\n+part"
        out, ok = apply_rewind(content, {"rewind_line": 2, "drop_tail": "\n+part"})
        assert ok and out == EARLIER + "```diff\n+whole"

    def test_a_single_partial_line_takes_no_newline_from_what_came_before(self):
        out, ok = apply_rewind(EARLIER + "part", {"rewind_line": 0, "drop_tail": "part"})
        assert ok and out == EARLIER

    def test_empty_drop_tail_changes_nothing(self):
        content = EARLIER + "whole\n"
        assert apply_rewind(content, {"rewind_line": 2, "drop_tail": ""}) == (content, True)

    def test_a_tail_the_consumer_does_not_hold_removes_nothing(self):
        content = EARLIER + "something else"
        assert apply_rewind(content, {"rewind_line": 1, "drop_tail": "\n+part"}) == (content, False)

    def test_an_event_without_drop_tail_is_applied_by_line_as_before(self):
        assert apply_rewind("l0\nl1\nl2 part", {"rewind_line": 2}) == ("l0\nl1", True)
        assert apply_rewind("l0\nl1", {"rewind_line": 2, "drop_tail": None}) == ("l0\nl1", True)
        for bad in (-1, 99, 1.5, True, None, "2"):
            assert apply_rewind("l0\nl1", {"rewind_line": bad}) == ("l0\nl1", False)
        assert apply_rewind("m\nm\nl0\nl1 part", {"rewind_line": 1}, line_offset=2) == ("m\nm\nl0", True)

    def test_dropped_tail(self):
        assert dropped_tail("a\nb\npart", "a\nb") == "\npart"
        assert dropped_tail("part", "") == "part"
        assert dropped_tail("a\n", "a\n") == ""


# ── emitter 1: output limit inside a code block ───────────────────────────

async def _cut_off_in_block(text):
    from app.message_stop_handler import MessageStopState, handle_message_stop
    ex = _stop_executor()

    async def no_more(*a, **k):
        if False:
            yield {}

    ex._continue_incomplete_code_block = no_more
    state = MessageStopState(assistant_text=text)
    events = await _collect(handle_message_stop(
        executor=ex, state=state, chunk={'stop_reason': 'max_tokens'},
        code_block_tracker={'in_block': True, 'block_type': 'diff', 'backtick_count': 3},
        conversation=[], system_content=None, mcp_manager=None,
        iteration_start_time=time.time(), conversation_id=None,
        iteration_usage=FakeIterationUsage(), iteration=1, track_yield=_identity))
    rewinds = [e for e in events if isinstance(e, dict) and e.get('type') == 'continuation_rewind']
    assert rewinds, "no rewind emitted"                 # the path ran
    return state, rewinds[0]


@pytest.mark.asyncio
async def test_cut_off_after_a_tool_call_keeps_the_earlier_part_of_the_turn():
    text = "```diff\n+a complete line\n+a line cut off mid-tok"
    state, ev = await _cut_off_in_block(text)
    out, ok = apply_rewind(EARLIER + text, ev)
    assert ok
    assert out == EARLIER + "```diff\n+a complete line"
    # The consumer now ends exactly where the executor's text does.
    assert out.endswith(state.assistant_text) and "mid-tok" not in out
    # The legacy field is still sent for older clients.
    assert ev["rewind_line"] == 2 and ev["drop_tail"] == "\n+a line cut off mid-tok"


@pytest.mark.asyncio
async def test_cut_off_on_a_line_boundary_removes_nothing():
    text = "```diff\n+a complete line\n"
    _, ev = await _cut_off_in_block(text)
    assert ev["drop_tail"] == ""
    assert apply_rewind(EARLIER + text, ev) == (EARLIER + text, True)


@pytest.mark.asyncio
async def test_first_iteration_cut_off_is_unchanged():
    text = "```diff\n+a complete line\n+part"
    _, ev = await _cut_off_in_block(text)
    assert apply_rewind(text, ev) == ("```diff\n+a complete line", True)


# ── emitter 2: transient fault mid-stream ─────────────────────────────────

@pytest.mark.asyncio
async def test_fault_mid_stream_after_earlier_content_keeps_it(tmp_path, monkeypatch):
    from app.providers.base import StreamEnd, TextDelta, UsageEvent
    from tests import test_mid_stream_resume as m
    monkeypatch.setenv("ZIYA_USER_CODEBASE_DIR", str(tmp_path))
    provider = m.ScriptedProvider([
        [TextDelta(content="The first part of the answer is here and it\nwas cut off mid-sen"),
         m._resumable_500()],
        [TextDelta(content=m.RESUME_TAIL), UsageEvent(input_tokens=5, output_tokens=5),
         StreamEnd(stop_reason="end_turn")],
    ])
    content, applied = EARLIER, None
    async for chunk in m._make_executor(provider).stream_with_tools(
            [{"role": "user", "content": "go"}], tools=[]):
        if chunk.get("type") == "continuation_rewind":
            content, applied = apply_rewind(content, chunk)
        elif chunk.get("type") == "text":
            content += chunk.get("content", "")
    assert applied is True
    assert content.startswith(EARLIER + "The first part of the answer is here and it")
    assert "mid-sen" not in content and "actual conclusion" in content


# ── the third consumer: stream_chunks' validation copy ────────────────────

def test_stream_chunks_applies_the_event_through_the_shared_helper():
    # accumulated_content in app/server.py also spans every iteration of the
    # turn; it cut by rewind_line too.
    src = open("app/server.py", encoding="utf-8").read()
    at = src.index("elif chunk.get('type') == 'continuation_rewind':")
    branch = src[at:src.index("elif chunk.get('type') == 'continuation_failed':", at)]
    assert "apply_rewind(accumulated_content, chunk)" in branch
    assert "accumulated_lines[:rewind_line]" not in branch
