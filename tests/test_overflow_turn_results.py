"""Mid-turn recovery sets this turn's earlier tool results aside instead of
losing the newest ones (app/utils/overflow_resend.py, step 3).

A request refused mid-turn used to have two ways on once older turns were
folded: shed the results the refused request added (the ones the model had
not read yet), or the card.  The results of the same turn the model had
already replied after stayed whole.  They are now kept in the retained-result
store and replaced by a stub naming a ``tr-`` handle.

The seam is driven for real: recover() -> the real encrypted store ->
read_page() returns the exact text the stub replaced.
"""
import copy

import pytest

from app.utils import handoff_prelude as hp
from app.utils import overflow_resend as orr
from app.utils import tool_history_rewrite as thr
from app.utils import tool_result_store as store

from tests.test_overflow_resend import CID, live, refusal, tool_round
from tests.test_tool_result_store import case  # noqa: F401 -- fixture
from tests.test_tributary_fold import A, H

_REAL_READER_OK = orr._reader_ok


@pytest.fixture(autouse=True)
def _clean(monkeypatch):
    monkeypatch.delenv("ZIYA_OVERFLOW_RECOVERY", raising=False)
    monkeypatch.setattr(orr, "_chars_per_token", lambda tokens, chars: 4.0)
    monkeypatch.setattr(orr, "_reader_ok", lambda tools: True)
    orr._reset_for_tests()
    hp.clear_pressure_cache()
    thr.clear_fold_savings()
    yield
    orr._reset_for_tests()


def _owner(cid=CID):
    from app.context import set_conversation_id
    set_conversation_id(cid)


def _turn(*bodies):
    """A turn in progress: one round per body.  The last body is the result
    the refused request added; the model replied after every other one."""
    conv = live([H("q0"), A("a0")])
    for b in bodies:
        tool_round(conv, b)
    return conv


def _results(conv):
    return [b["content"] for m in conv if isinstance(m.get("content"), list)
            for b in m["content"] if isinstance(b, dict) and b.get("type") == "tool_result"]


OLD_A = "ALPHA " + "a" * 30_000
OLD_B = "BRAVO " + "b" * 30_000
NEWEST = "NEWEST " + "n" * 3_000


def test_earlier_results_are_set_aside_and_read_back_whole_the_newest_is_kept(case):
    _owner()
    conv = _turn(OLD_A, OLD_B, NEWEST)
    assert orr.recover(CID, copy.deepcopy(conv), 3, refusal(1010), server_turn=False,
                       project_root=None)["steps"][0]["kind"] == "shed_results"   # control: the old path
    orr.stash(CID, [])
    out = orr.recover(CID, conv, 3, refusal(1010), server_turn=False, project_root=str(case[0]))
    assert [s["kind"] for s in out["steps"]] == ["fold_turn_results"]
    first, second, newest = _results(conv)
    # 1,010 of 1,000 with a 950 fit: one result is enough, the oldest goes.
    assert second == OLD_B and newest == NEWEST
    assert "ALPHA" not in first and "30,006 characters" in first
    handle = out["steps"][0]["items"][0]
    assert handle in first and "tool_result_read" in first
    # The real store returns exactly what left the prompt.
    page = store.read_page(handle)
    assert page["total_chars"] == len(OLD_A) and page["text"] == OLD_A[:len(page["text"])]
    assert store.read_page(handle, offset=page["next_offset"])["text"].startswith("a")
    assert out["steps"][0]["savedTokens"] > 7000 and out["projectedTokens"] < 1010
    assert "set aside 1 earlier tool result of this turn" in out["line"]
    assert "removed this turn's" not in out["line"]
    assert orr.attempt_history(CID)[-1]["recovery"] == "fold_turn_results"


def test_as_many_as_the_overshoot_needs_oldest_first(case):
    _owner()
    conv = _turn(OLD_A, OLD_B, NEWEST)
    out = orr.recover(CID, conv, 3, refusal(960 + 9_000), server_turn=False,
                      project_root=str(case[0]))
    first, second, newest = _results(conv)
    assert len(out["steps"][0]["items"]) == 2
    assert "ALPHA" not in first and "BRAVO" not in second and newest == NEWEST


def test_signed_thinking_after_the_first_changed_result_is_removed(case):
    _owner()
    conv = _turn(OLD_A, NEWEST)
    kinds = lambda: [[b.get("type") for b in m["content"]] for m in conv
                     if m["role"] == "assistant" and isinstance(m["content"], list)]
    assert kinds() == [["thinking", "tool_use"], ["thinking", "tool_use"]]      # control
    assert orr.recover(CID, conv, 2, refusal(1010), server_turn=False, project_root=str(case[0]))
    # The first call was signed before its result existed; the reply after it was not.
    assert kinds() == [["thinking", "tool_use"], ["tool_use"]]


def test_a_server_started_turn_gets_it_too_and_is_never_shed(case):
    _owner()
    conv = _turn(OLD_A, NEWEST)
    out = orr.recover(CID, conv, 2, refusal(1010), server_turn=True, project_root=str(case[0]))
    assert [s["kind"] for s in out["steps"]] == ["fold_turn_results"]
    assert _results(conv)[-1] == NEWEST


def test_without_the_reader_or_the_store_nothing_is_set_aside(case, monkeypatch):
    _owner()
    conv = _turn(OLD_A, "r" * 50_000)
    monkeypatch.setattr(orr, "_reader_ok", lambda tools: False)
    out = orr.recover(CID, conv, 2, refusal(1010), server_turn=False, project_root=str(case[0]))
    assert [s["kind"] for s in out["steps"]] == ["shed_results"] and _results(conv)[0] == OLD_A
    # The store refuses: the result stays whole and shedding stands in.
    orr.stash(CID, [])
    monkeypatch.setattr(orr, "_reader_ok", lambda tools: True)
    monkeypatch.setattr(orr, "_retain_result", lambda *a, **k: None)
    conv = _turn(OLD_A, "r" * 50_000)
    out = orr.recover(CID, conv, 2, refusal(1010), server_turn=False, project_root=str(case[0]))
    assert [s["kind"] for s in out["steps"]] == ["shed_results"] and _results(conv)[0] == OLD_A


def test_only_text_results_of_a_useful_size_are_offered():
    conv = _turn("small", OLD_A, NEWEST)
    conv[4]["content"][0]["content"] = [{"type": "image", "source": {}}, {"type": "text", "text": "x" * 9000}]
    conv.insert(-2, {"role": "tool", "tool_call_id": "c1", "content": "OPENAI " + "o" * 5000})
    conv.insert(-2, {"role": "user", "content": [
        {"toolResult": {"toolUseId": "c2", "content": [{"text": "CONVERSE " + "c" * 5000}]}}]})
    got = orr._turn_results(conv)
    assert [(r[2], r[3][:6]) for r in got] == [
        ("anthropic", "ALPHA "), ("openai", "OPENAI"), ("converse", "CONVER")]
    # The newest result (after the last assistant message) is never offered.
    assert all("NEWEST" not in r[3] for r in got)
    # A stub is not set aside a second time.
    got[0][1]["content"] = orr.TURN_FOLD_STUB.format(chars=3, handle="tr-" + "0" * 32) + "x" * 3000
    assert [r[2] for r in orr._turn_results(conv)] == ["openai", "converse"]


def test_the_reader_check_fails_closed_on_the_requests_tools():
    # The module's own check, not the fixture's stand-in: a request whose
    # tools do not name the reader cannot page a result back.
    assert _REAL_READER_OK([{"name": "mcp_run_shell_command"}]) is False
