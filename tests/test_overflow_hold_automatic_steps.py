"""A resume from the recovery card takes the automatic steps the card counted
(app/utils/overflow_hold.py ``apply_automatic``, ``hold_turn``).

The card's projection and pre-selected turns subtract the fold and the tool
move as already taken, but the executor's recovery takes them only when they
are enough by themselves; when they were not, the card was shown and a
resume applied only the mutes and file removals, sending more than the
person chose against.

Seams: the stash the history rewrite left and the real bench -> the hold's
resume -> the live message list and the request's tool filter.
"""
import inspect

import pytest

from app.utils import handoff_prelude as hp
from app.utils import overflow_hold as oh
from app.utils import overflow_resend as orr
from app.utils import tool_history_rewrite as thr
from app.utils.tool_history_rewrite import rewrite_tool_history

from tests.test_overflow_tool_move import ALL_TOOLS, PAYLOAD, withheld, world  # noqa: F401
from tests.test_overflow_resend import _two_quests
from tests.test_tributary_fold import GATED

CID = "conv-hold-automatic"


@pytest.fixture(autouse=True)
def _clean(monkeypatch):
    monkeypatch.setattr(orr, "_chars_per_token", lambda tokens, chars: 4.0)
    monkeypatch.setattr(oh, "POLL_S", 0.01)
    monkeypatch.setattr(oh, "_has_viewer", lambda cid: True)
    for reset in (oh._reset_for_tests, orr._reset_for_tests, hp.clear_pressure_cache,
                  thr.clear_fold_savings):
        reset()
    yield
    for reset in (oh._reset_for_tests, orr._reset_for_tests, hp.clear_pressure_cache,
                  thr.clear_fold_savings):
        reset()


def _foldable_conv():
    out = rewrite_tool_history(_two_quests(), elide_redundant=False, fold=GATED,
                               conversation_id=CID, pressure=thr.FoldPressure(1, 100_000))
    conv = [{"role": "user" if m["type"] == "human" else "assistant", "content": m["content"]}
            for m in out]
    return conv + [{"role": "user", "content": "go"}]


def flat(conv):
    return "".join(str(m.get("content")) for m in conv)


def _record(*kinds):
    return {"limit": 1000, "attempts": [{"iteration": 1, "tokens": 1010, "outcome": "refused"}],
            "options": [], "steps": [{"kind": k, "savedTokens": 10} for k in kinds]}


def test_the_record_fold_is_taken_on_the_live_list():
    conv = _foldable_conv()
    assert "tributary tb-" not in flat(conv)
    assert oh.apply_automatic(CID, conv, _record()) == ([], False)           # control
    assert "tributary tb-" not in flat(conv)
    assert oh.apply_automatic(CID, conv, _record("fold")) == (["fold"], False)
    assert flat(conv).count("tributary tb-") == 2


def test_the_record_tool_move_is_taken_and_asks_for_a_rebuild(world):
    conv = [{"role": "user", "content": "go"}]
    taken, retool = oh.apply_automatic(world.a, conv, _record("tools_within_reach"),
                                       project_root=world.root, all_tools=ALL_TOOLS, tools=PAYLOAD)
    assert (taken, retool) == (["tools"], True)
    assert withheld(world, world.a) == ["create_issue", "list_boards", "list_channels",
                                        "post_message"]
    assert "Nothing is disabled" in flat(conv)


async def _hold(conv, record, body):
    decision = None
    async for ev in oh.hold_turn(CID, conv, "", {"recovery": record}):
        if ev.get("type") == oh.EVENT and ev.get("state") == "opened":
            assert oh.answer(ev["hold_id"], body)
        if ev.get("type") == oh.DECISION:
            decision = ev
    return decision


@pytest.mark.asyncio
async def test_a_resume_with_nothing_chosen_still_takes_the_counted_steps():
    conv = _foldable_conv()
    decision = await _hold(conv, _record("fold"), {"action": "resume"})
    assert decision["resume"] is True and decision["outcome"] == "resume"
    assert decision["retool"] is False
    assert "folded older tool hunts" in decision["line"]
    assert flat(conv).count("tributary tb-") == 2
    assert orr.attempt_history(CID)[-1]["recovery"] == "hold:fold"


@pytest.mark.asyncio
async def test_control_a_record_without_steps_and_no_choice_resumes_nothing():
    conv = _foldable_conv()
    decision = await _hold(conv, _record(), {"action": "resume"})
    assert decision["resume"] is False and decision["outcome"] == "nothing_applied"
    assert "tributary tb-" not in flat(conv)


def test_the_executor_passes_its_tools_and_rebuilds_after_a_resume():
    from app.streaming_tool_executor import StreamingToolExecutor
    src = inspect.getsource(StreamingToolExecutor._stream_with_tools_impl)
    call = src[src.index("overflow_hold.hold_turn("):]
    assert "all_tools=all_tools, tools=bedrock_tools" in call[:600]
    assert "if _ov_retool:" in call[:2400] and "_load_and_prepare_tools(" in call[:2400]
