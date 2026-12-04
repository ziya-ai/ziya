"""Under pressure the fold's grace period yields (app/utils/tool_history_rewrite.py
``plan_folds``, ``fold_alternates``).

Reported 2026-12-04 (conversation 49a7a385): the last two turns were long
tool hunts, one of them five assistant messages long.  The current question
is not in the replayed history, so every reply was inside the two-message
grace and nothing folded: six foldable spans (928k characters) were sent at
99.6% of the window, and the mid-turn recovery had nothing to fold either.

Seams: the history the provider is sent (rewrite_tool_history) and the live
message list a refused request is folded in (stash -> overflow_resend.recover).
"""
import pytest

from app.utils import handoff_prelude as hp
from app.utils import overflow_resend as orr
from app.utils import tool_history_rewrite as thr
from app.utils.tool_history_rewrite import rewrite_tool_history

from tests.test_overflow_resend import quest
from tests.test_tributary_fold import A, GATED, H, ON, _texts

CID = "conv-fold-grace-pressure"
LIMIT = 100_000
FULL = thr.FoldPressure(tokens=10 * LIMIT, limit=LIMIT)
LOW = thr.FoldPressure(tokens=int(0.5 * LIMIT), limit=LIMIT)


@pytest.fixture(autouse=True)
def _clean(monkeypatch):
    monkeypatch.setattr(orr, "_chars_per_token", lambda tokens, chars: 4.0)
    orr._reset_for_tests()
    hp.clear_pressure_cache()
    thr.clear_fold_savings()
    yield
    orr._reset_for_tests()
    hp.clear_pressure_cache()
    thr.clear_fold_savings()


def _marathon():
    """A turn, then a turn of three replies.  The question being answered
    now is not in the history, so all four replies are inside the grace."""
    return [H("q0"), A(quest("a", "answer zero")), H("q1"),
            A(quest("b", "answer 1a")), A(quest("c", "answer 1b")), A(quest("d", "answer 1c"))]


def folded(history):
    return ["tributary tb-" in t for t in _texts(history)]


def test_under_pressure_the_grace_yields_except_for_the_newest_reply():
    out = rewrite_tool_history(_marathon(), elide_redundant=False, fold=GATED, pressure=FULL)
    assert folded(out) == [True, True, True, False]
    newest = _texts(out)[-1]
    assert "dg line 007" in newest and newest.rstrip().endswith("answer 1c")
    assert _texts(out)[0].rstrip().endswith("answer zero")      # the reward prose stays


def test_without_pressure_the_grace_holds():
    for kw in ({"fold": GATED, "pressure": LOW}, {"fold": GATED}, {"fold": ON}):
        assert folded(rewrite_tool_history(_marathon(), elide_redundant=False, **kw)) == [False] * 4


def test_the_grace_yields_only_as_far_as_the_pressure_needs(monkeypatch):
    monkeypatch.setattr(thr, "_chars_to_tokens", lambda c: int(c / 4))
    saving = thr.fold_saving_chars(thr.classify_fold(quest("a", "answer zero"), GATED)) // 4
    limit = int(saving / (thr.FOLD_PRESSURE_HYSTERESIS * 1.5))
    just_over = thr.FoldPressure(tokens=int(0.8 * limit) + 1, limit=limit)
    out = rewrite_tool_history(_marathon(), elide_redundant=False, fold=GATED, pressure=just_over)
    assert folded(out) == [True, False, False, False]            # oldest first


def test_a_span_past_the_grace_still_folds_before_one_inside_it(monkeypatch):
    monkeypatch.setattr(thr, "_chars_to_tokens", lambda c: int(c / 4))
    hist = [H("q0"), A(quest("o", "old answer")), H("q1"), A("plain"),
            H("q2"), A(quest("n", "new answer")), A("latest")]
    saving = thr.fold_saving_chars(thr.classify_fold(hist[1]["content"], GATED)) // 4
    limit = int(saving / (thr.FOLD_PRESSURE_HYSTERESIS * 1.5))
    out = rewrite_tool_history(hist, elide_redundant=False, fold=GATED,
                               pressure=thr.FoldPressure(tokens=int(0.8 * limit) + 1, limit=limit))
    assert folded(out) == [True, False, False, False]
    out = rewrite_tool_history(hist, elide_redundant=False, fold=GATED, pressure=FULL)
    assert folded(out) == [True, False, True, False]


def test_a_pinned_reply_inside_the_grace_is_not_folded():
    hist = _marathon()
    hist[3] = {**hist[3], "foldPinned": True}
    out = rewrite_tool_history(hist, elide_redundant=False, fold=GATED, pressure=FULL)
    assert folded(out) == [True, False, True, False]


def test_a_refused_request_folds_the_replies_inside_the_grace():
    out = rewrite_tool_history(_marathon(), elide_redundant=False, fold=GATED,
                               conversation_id=CID, pressure=LOW)
    assert folded(out) == [False] * 4                            # nothing folded before sending
    conv = [{"role": "user" if m["type"] == "human" else "assistant", "content": m["content"]}
            for m in out]
    conv += [{"role": "user", "content": "q2"},
             {"role": "assistant", "content": [{"type": "tool_use", "id": "t1",
                                                 "name": "file_read", "input": {}}]},
             {"role": "user", "content": [{"type": "tool_result", "tool_use_id": "t1",
                                            "content": "r"}]}]
    alts = orr._alternates[CID]
    assert len(alts) == 3                                        # the newest reply is not offered
    total = sum(len(a[0]) - len(a[1]) for a in alts)
    tokens = int(0.95 * 1000 + (total - 50) / (4.0 * orr.SAFETY))
    got = orr.recover(CID, conv, 1, f"prompt is too long: {tokens} tokens > 1000 maximum",
                      server_turn=False)
    assert got is not None and [s["kind"] for s in got["steps"]] == ["fold"]
    texts = [m["content"] for m in conv[:6] if m["role"] == "assistant"]
    assert ["tributary tb-" in t for t in texts] == [True, True, True, False]
    assert "dg line 007" in texts[-1]
