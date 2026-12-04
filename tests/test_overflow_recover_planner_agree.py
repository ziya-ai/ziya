"""The executor's recovery and the recovery planner must agree on a refusal
(app/utils/overflow_resend.py ``recover`` / app/utils/overflow_collect.py
``error_chunk``).

Reported 2026-12-04 (conversation 49a7a385): a request refused at 1,000,494
of 1,000,000 tokens mid-turn ended in the bare "Content Too Large" error,
with no recovery line, no card and no hold.  Nothing was foldable and the
never-called MCP tools were 137k characters.  ``recover`` wanted the
overshoot padded by 1.25 (154k) and declined; the planner, with no padding,
called the same prompt "recovered", and ``error_chunk`` returns nothing for
that outcome.

Seams: the real chat record and bench say which tools can move -> recover
and the planner read the same refusal -> one of them must act.  Storage and
the bench are real (the ``world`` fixture).
"""
import copy
from unittest.mock import patch

from app.utils import overflow_collect as oc
from app.utils import overflow_resend as orr
from app.utils import overflow_tool_move as otm

from tests.test_overflow_tool_move import ALL_TOOLS, PAYLOAD, withheld, world  # noqa: F401

CPT = 4.0


def _mid_turn():
    """A person's turn refused after its first tool call; the result is small."""
    return [{"role": "user", "content": "go"},
            {"role": "assistant", "content": [
                {"type": "tool_use", "id": "t1", "name": "file_read", "input": {}}]},
            {"role": "user", "content": [
                {"type": "tool_result", "tool_use_id": "t1", "content": "r" * 100}]}]


def _refusal_between(world, conv):
    """A refusal whose overshoot the movable tools cover, but not padded."""
    movable = sum(m.chars for m in otm.plan_for(world.root, world.a, conv, ALL_TOOLS, PAYLOAD))
    assert movable > 10_000                               # the fixture has tools to move
    overshoot_chars = movable / 1.1                       # must < movable < must * SAFETY
    assert overshoot_chars * orr.SAFETY > movable + 100   # ...even with the result shed
    tokens = int(0.95 * 1000 + overshoot_chars / CPT)
    return f"prompt is too long: {tokens} tokens > 1000 maximum", movable


def test_what_the_planner_calls_recovered_the_executor_recovers(world):
    conv = _mid_turn()
    error, _movable = _refusal_between(world, conv)
    orr.stash(world.a, [])
    with patch.object(orr, "_chars_per_token", lambda t, c: CPT):
        planned = oc.record_for(world.a, copy.deepcopy(conv), "", 1, error, record={},
                                selection=[], server_turn=False, project_root=world.root,
                                all_tools=ALL_TOOLS, tools=PAYLOAD)
        assert planned["outcome"] == "recovered"          # the planner's verdict
        assert [s["kind"] for s in planned["steps"]] == ["tools_within_reach"]
        out = orr.recover(world.a, conv, 1, error, server_turn=False, project_root=world.root,
                          all_tools=ALL_TOOLS, tools=PAYLOAD)
    assert out is not None and out["retool"] is True
    # Lossless steps only: the turn's tool result is still there.
    assert [s["kind"] for s in out["steps"]] == ["tools_within_reach"]
    assert conv[2]["content"][0]["content"] == "r" * 100
    assert withheld(world, world.a) == ["create_issue", "list_boards", "list_channels",
                                        "post_message"]
    assert out["projectedTokens"] <= 950


def test_below_the_overshoot_a_persons_turn_still_sheds_or_gets_the_card(world):
    """Control: the padded target still decides when something lossy is needed."""
    conv = _mid_turn()
    orr.stash(world.a, [])
    with patch.object(orr, "_chars_per_token", lambda t, c: CPT):
        out = orr.recover(world.a, conv, 1, "prompt is too long: 900000 tokens > 1000 maximum",
                          server_turn=False, project_root=world.root,
                          all_tools=ALL_TOOLS, tools=PAYLOAD)
    assert out is None and withheld(world, world.a) == []
    assert conv == _mid_turn()


def test_a_recovered_verdict_nobody_applied_becomes_the_card_not_the_bare_error(world):
    conv = _mid_turn()
    error, _movable = _refusal_between(world, conv)
    orr.stash(world.a, [])
    kw = dict(record={}, selection=[], server_turn=False, project_root=world.root,
              all_tools=ALL_TOOLS, tools=PAYLOAD)
    with patch.object(orr, "_chars_per_token", lambda t, c: CPT):
        # The executor may not move tools here (a tool allowlist), so its
        # recovery declines; the planner does not know that.
        assert orr.recover(world.a, conv, 1, error, server_turn=False, project_root=world.root,
                           all_tools=ALL_TOOLS, tools=PAYLOAD, allow_tool_move=False) is None
        assert oc.record_for(world.a, conv, "", 1, error, **kw)["outcome"] == "recovered"
        chunk = oc.error_chunk(world.a, conv, "", 1, error, **kw)
    assert chunk is not None and chunk["error"] == "context_size_error"
    rec = chunk["recovery"]
    assert rec["outcome"] == "card" and rec["steps"] == []
    assert rec["decidedBy"] == "person"
