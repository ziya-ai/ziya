"""Iteration-budget notices (app/agents/turn_loop/budget.py).

The functions were lifted out of ``_stream_with_tools_impl``; that the loop
still calls them is asserted by the ``budget_notices_cap_40`` scenario of
tests/test_stream_loop_characterization.py and by the wiring test below.
"""
from pathlib import Path

import pytest

from app.agents.turn_loop.budget import append_model_notice, iteration_budget_notice
from tests.turn_loop_source import executor_module_source

ROOT = Path(__file__).resolve().parents[1]


def _run(max_iterations):
    """{iteration: notice} over a whole budget, with one fired-tier set."""
    fired = set()
    out = {}
    for i in range(max_iterations):
        n = iteration_budget_notice(i, max_iterations, fired)
        if n:
            out[i] = n
    return out


def test_countdown_fires_at_five_two_and_one_remaining():
    notices = _run(10)
    assert "5 iterations remaining" in notices[5]
    assert "only 2 iterations remaining" in notices[8]
    assert "FINAL ITERATION" in notices[9]
    # 4 and 3 remaining say nothing.
    assert 6 not in notices and 7 not in notices


def test_proportional_tiers_each_fire_once_before_the_countdown():
    notices = _run(200)
    assert "used 75%" in notices[150] and "(150 of 200); 50 remain" in notices[150]
    assert "used 90%" in notices[180]
    assert "used 95%" in notices[190]
    # 99% (iteration 198) is inside the countdown: 2 remaining wins.
    assert "only 2 iterations remaining" in notices[198]
    assert sorted(notices) == [150, 180, 190, 195, 198, 199]
    assert "5 iterations remaining" in notices[195]


def test_small_budget_never_reports_a_tier_and_the_countdown_together():
    # At 8, 75% is iteration 6 = 2 remaining: only the countdown speaks.
    notices = _run(8)
    assert sorted(notices) == [3, 6, 7]
    assert all("Iteration Budget" not in n for n in notices.values())


def test_a_coarse_step_reports_the_highest_tier_and_marks_all_crossed():
    fired = set()
    n = iteration_budget_notice(960, 1000, fired)       # crosses 75, 90, 95 at once
    assert "used 95%" in n
    assert fired == {0.75, 0.90, 0.95}
    assert iteration_budget_notice(961, 1000, fired) is None


def test_zero_budget_and_early_iterations_say_nothing():
    assert iteration_budget_notice(0, 0, set()) is None
    assert iteration_budget_notice(0, 1000, set()) is None


def test_notice_joins_a_trailing_tool_result_turn():
    conv = [{"role": "assistant", "content": "x"},
            {"role": "user", "content": [{"type": "tool_result", "tool_use_id": "t", "content": "r"}]}]
    append_model_notice(conv, "[System: n]")
    assert len(conv) == 2                                # no second user turn
    assert conv[-1]["content"][-1] == {"type": "text", "text": "[System: n]"}


def test_notice_joins_a_trailing_text_user_turn():
    conv = [{"role": "user", "content": "question"}]
    append_model_notice(conv, "[System: n]")
    assert conv == [{"role": "user", "content": "question\n\n[System: n]"}]


@pytest.mark.parametrize("start", [(), ({"role": "assistant", "content": "done"},)])
def test_notice_becomes_a_user_turn_otherwise(start):
    conv = [dict(m) for m in start]      # fresh list: the function mutates it
    before = len(conv)
    append_model_notice(conv, "[System: n]")
    assert len(conv) == before + 1
    assert conv[-1] == {"role": "user", "content": "[System: n]"}


def test_the_loop_calls_these_and_keeps_no_copy():
    """Seam: the executor uses the module and the inline chain is gone."""
    src = executor_module_source()
    assert "iteration_budget_notice(" in src
    assert "append_model_notice(conversation, _notice)" in src
    assert "**Iteration Limit Notice:**" not in src
    assert "**FINAL ITERATION:**" not in src
