"""The iteration head and the ends of a turn, run (app/agents/turn_loop/).

What the loop asks its collaborators at the start of an iteration
(``iteration.iteration_head``: the automatic handoff, the baseline probe)
and where a model call ends (``accounting.append_iteration_messages``,
``outcome.finish_with_text``): the notes appended after tool results, the
research-offer judge and the research gate, the image compaction sweep,
passback blocks and quiet thinking.

These replace source-text assertions that read the same contracts out of
the loop's text (in test_auto_handoff, test_baseline_excludes_deferred_tools,
test_baseline_per_toolset, test_request_tool_defs, test_already_shown_note,
test_serial_reads_nudge, test_decide_no_tool_outcome_research_offer,
test_research_mode_wiring, test_image_result_compaction,
test_mcp_native_tool_search and test_thinking_display_options).  They drive
the real loop with the scripted provider of
tests/test_stream_loop_characterization.py.
"""
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from app.providers.base import PassbackBlock, StreamEnd, TextDelta, ThinkingDelta, UsageEvent
from app.utils.auto_handoff import Step
from app.utils.mcp_ondemand import TOOL_SEARCH_TYPE
from app.utils.research_offer import RESEARCH_OFFER_CONTINUE_NOTE
from app.utils.token_calibrator import TokenCalibrator
from tests.test_stream_loop_characterization import TOOL, _FakeTool, _run, _text, _tool_round

CID = "ie-conv"


def _texts(events):
    return "".join(e.get("content", "") for e in events if isinstance(e, dict) and e.get("type") == "text")


def _last_user(conv):
    return json.dumps(next(m for m in reversed(conv) if m["role"] == "user")["content"])


# -- the iteration head ---------------------------------------------------------------

@pytest.mark.asyncio
async def test_the_handoff_check_is_asked_before_every_model_call_and_can_end_the_turn():
    asked = []

    async def at_iteration(conversation_id, iteration, **k):
        asked.append((conversation_id, iteration))
        if iteration == 1:
            return Step(notice="Write your handoff draft now.")
        if iteration == 2:
            return Step(action="handoff", text="Continued in a new conversation.")
        return Step()
    with patch("app.utils.auto_handoff.at_iteration", at_iteration):
        trace, provider, events, _ex = await _run(
            [_tool_round("t1"), _tool_round("t2"), _text("never sent")],
            conversation_id=CID, raw=True)
    assert asked == [(CID, 0), (CID, 1), (CID, 2)]
    assert trace["model_calls"] == 2                          # no call after the handoff
    assert "Write your handoff draft now." in json.dumps(provider.calls[1])   # for the model
    assert "Write your handoff draft" not in _texts(events)                   # not shown
    assert "Continued in a new conversation." in _texts(events)
    assert events[-1]["type"] == "stream_end"


def _tools_with_a_deferred_one(ex):
    async def load(*a, **k):
        return [_FakeTool(TOOL)], [{"name": TOOL}, {"name": "far", "defer_loading": True},
                                   {"type": TOOL_SEARCH_TYPE, "name": "tool_search"}], set(), set(), set()
    ex._load_and_prepare_tools = load


@pytest.mark.asyncio
@pytest.mark.parametrize("recalled, probes", [(True, 0), (False, 1)])
async def test_the_baseline_is_decided_per_in_context_tool_set(recalled, probes):
    asked = []

    def recall(self, family, tools):
        asked.append((family, [t.get("name") for t in tools]))
        return recalled
    usage = []

    def prepare(ex):
        _tools_with_a_deferred_one(ex)
        ex._handle_usage_event = MagicMock(side_effect=lambda *a: usage.append(dict(a[-1])))
    with patch.object(TokenCalibrator, "recall_baseline", recall):
        trace, provider, _e, _ex = await _run(
            [[UsageEvent(input_tokens=5, output_tokens=1), TextDelta(content="Hi."),
              StreamEnd(stop_reason="end_turn")]],
            conversation_id=CID, prepare=prepare, raw=True)
    # (The harness itself asks once more after the turn, with no tools.)
    assert asked[0] == ("claude", [TOOL])                     # deferred tools left out
    assert len(provider.measure_calls) == probes
    # The usage handler reads the stream's baseline by the same tool set.
    assert [t.get("name") for t in usage[0]["baseline_tools"]] == [TOOL]


# -- after the tool results --------------------------------------------------------------

@pytest.mark.asyncio
async def test_the_already_shown_note_follows_the_tool_results():
    seen = []

    def prepare(ex):
        ex._should_note_already_shown = lambda text, ran: seen.append((text, ran)) or True
        ex._already_shown_note = lambda n: f"[{n} chars already shown]"
    trace, provider, _e, _ex = await _run([_tool_round("t1", text="Long reply."), _text("Done.")],
                                          prepare=prepare, raw=True)
    assert seen[0] == ("Long reply.", True)
    last = _last_user(provider.calls[1])
    assert "[11 chars already shown]" in last and '"tool_result"' in last


@pytest.mark.asyncio
async def test_one_serial_read_tracker_per_turn_sees_each_round_and_its_note_is_sent():
    from app.utils import serial_reads_nudge as srn
    made = []

    class Rec(srn.SerialReadTracker):
        def __init__(self):
            super().__init__()
            self.rounds = []
            made.append(self)

        def observe(self, calls):
            calls = list(calls)
            self.rounds.append(calls)
            return "SERIAL NOTE" if len(self.rounds) == 2 else None
    with patch("app.utils.serial_reads_nudge.SerialReadTracker", Rec):
        trace, provider, _e, _ex = await _run(
            [_tool_round("r1"), _tool_round("r2"), _text("Done.")], raw=True)
    assert len(made) == 1                                     # once per turn, not per iteration
    assert made[0].rounds == [[(TOOL, {"value": "r1"})], [(TOOL, {"value": "r2"})]]
    assert "SERIAL NOTE" in _last_user(provider.calls[2])
    assert "SERIAL NOTE" not in json.dumps(provider.calls[1])


@pytest.mark.asyncio
async def test_signed_thinking_is_stripped_from_where_images_were_compacted():
    import app.utils.image_result_compaction as irc
    strip = MagicMock(return_value=0)
    with patch.object(irc, "first_changed_image_message", lambda before, after: 1), \
            patch.object(irc, "strip_signed_thinking_after", strip):
        trace, provider, _e, _ex = await _run([_tool_round("t1"), _text("Done.")], raw=True)
    (conv, first), = [c.args for c in strip.call_args_list]
    assert first == 1 and conv[0]["role"] == "user"


@pytest.mark.asyncio
async def test_a_passback_block_is_echoed_on_the_assistant_turn():
    block = {"type": "server_tool_use", "id": "srv1", "name": "tool_search", "input": {}}
    trace, provider, _e, _ex = await _run(
        [[PassbackBlock(block=block, index=0)] + _tool_round("t1"), _text("Done.")], raw=True)
    assistant = next(m for m in provider.calls[1] if m["role"] == "assistant")
    assert {"type": "server_tool_use"} in assistant["content"]


# -- the end of a turn with text ---------------------------------------------------------

def _decider(*verdicts):
    it = iter(verdicts)

    def prepare(ex):
        ex._decide_no_tool_outcome = MagicMock(side_effect=lambda **k: next(it))
    return prepare


@pytest.mark.asyncio
@pytest.mark.parametrize("yes", [True, False])
async def test_an_offer_to_investigate_is_judged_and_continued_only_on_yes(yes):
    judge = AsyncMock(return_value=yes)
    with patch("app.agents.turn_loop.outcome.judge_research_offer", judge):
        trace, provider, _e, _ex = await _run(
            [_text("Want me to dig into X?"), _text("Dug in.")],
            prepare=_decider(("judge_offer", "offer", None), ("end", "complete_response", None)), raw=True)
    judge.assert_awaited_once_with("Want me to dig into X?")
    assert trace["model_calls"] == (2 if yes else 1)
    if yes:
        assert RESEARCH_OFFER_CONTINUE_NOTE[:40] in json.dumps(provider.calls[1])


@pytest.mark.asyncio
async def test_the_research_gate_is_asked_at_the_end_and_can_continue_the_turn():
    asked = []

    async def gate(mode, state, **k):
        asked.append((mode, id(state), k["reason"], k["answer"]))
        if len(asked) == 1:
            return SimpleNamespace(action="continue", note="Settle item 1.", notice="Open: item 1.")
        return SimpleNamespace(action="end", note="", notice="")

    decide = _decider(("end", "complete_response", None), ("end", "no_prefill_end", None))

    def prepare(ex):
        ex.research_mode = "deep"
        decide(ex)
    with patch("app.agents.turn_loop.outcome.research_gate_at_turn_end", gate):
        trace, provider, events, _ex = await _run(
            [_text("First answer."), _text("Settled.")], prepare=prepare, raw=True)
    # The decider's reason for the end is passed on as it is.
    assert [(a[0], a[2], a[3]) for a in asked] == [("deep", "complete_response", "First answer."),
                                                   ("deep", "no_prefill_end", "Settled.")]
    assert asked[0][1] == asked[1][1]                         # one gate state per turn
    assert trace["model_calls"] == 2 and "Open: item 1." in _texts(events)
    assert _last_user(provider.calls[1]) == json.dumps("Settle item 1.")


# -- thinking display ---------------------------------------------------------------------

@pytest.mark.asyncio
@pytest.mark.parametrize("display, shown", [("quiet", False), ("summarized", True)])
async def test_quiet_thinking_is_not_shown(display, shown):
    def prepare(ex):
        cfg = MagicMock(max_output_tokens=8192)
        cfg.thinking.display = display
        ex._build_provider_config = MagicMock(return_value=cfg)
    _t, _p, events, _ex = await _run(
        [[ThinkingDelta(content="pondering"), TextDelta(content="Answer."),
          StreamEnd(stop_reason="end_turn")]], prepare=prepare, raw=True)
    assert any(e.get("type") == "thinking" for e in events) is shown
    assert "Answer." in _texts(events)
