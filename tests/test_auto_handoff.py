"""Automatic handoff for server-started turns (app/utils/auto_handoff.py).

Real records under a temp ZIYA_HOME, the real relay, the real server turn
and the real join; only the model stream is replaced.  Seams:

  * pressure -> notice -> draft -> the turn is told to end and a
    continuation exists, is running, and carries the draft;
  * the continuation holds the source's ROLE: it answers to the source's
    spawner (chat_post "parent"), it is what the spawner's join waits on,
    and the source's own children report to it;
  * a provider rejection ends in the same handoff, from the server turn
    writer, while the source's turn still counts as running;
  * an interactive turn is never touched (control for every positive).
"""
import copy
import inspect
import time

import pytest

import app.agents.chat_turn_relay as relay
from app.utils import auto_handoff as ah
from app.utils import chat_post as cp
from app.utils import chat_spawn as sp
from app.utils import handoff_prelude as hp
from app.utils import server_turn as st
from app.utils import spawn_join as sj

from tests.test_chat_spawn import ITEMS, _ask, _chat_files  # noqa: F401
from tests.test_server_turn import (  # noqa: F401 -- env is a fixture
    B, DONE, _disk, _write, env, factory, resolve, text, wait_done,
)
from tests.test_spawn_join import _spawn_reporting

DRAFT = "## Objective\nfind X\n\n## State\nhalf done; Y is ruled out"


@pytest.fixture(autouse=True)
def _clean(monkeypatch):
    for var in ("ZIYA_AUTO_HANDOFF", "ZIYA_AUTO_HANDOFF_TURN_START_RATIO"):
        monkeypatch.delenv(var, raising=False)
    sp._reset_for_tests()
    ah._reset_for_tests()
    hp.clear_pressure_cache()
    yield
    sp._reset_for_tests()
    ah._reset_for_tests()
    hp.clear_pressure_cache()


def start(calls=None, frames=None, fail=False):
    async def _start(cid, trigger, mode):
        if calls is not None:
            calls.append((cid, trigger, mode))
        if fail:
            raise RuntimeError("no model")
        return await st.start_server_turn(
            cid, trigger, stream_factory=factory(frames or [text("picking up"), DONE], {}),
            resolve_model=resolve, research_mode=mode)
    return _start


def _write_draft(cid, document=DRAFT):
    raw = _disk(B, cid)
    now = int(time.time() * 1000)
    raw["handoffDraft"] = {"document": document, "generatedAt": now, "updatedAt": now}
    _write(B, cid, raw)


async def _step(cid, iteration, pressure, **kw):
    kw.setdefault("server_turn", True)
    kw.setdefault("start_turn", start())
    return await ah.at_iteration(cid, iteration, pressure=pressure, **kw)


REFUSAL = "prompt is too long: 1003527 tokens > 1000000 maximum"


def _refused_request():
    """A request the provider refuses: an accepted prompt, the model's
    reply, and the tool results that reply's calls returned."""
    return [
        {"role": "user", "content": "go"},
        {"role": "assistant", "content": [
            {"type": "tool_use", "id": "t1", "name": "read", "input": {}},
            {"type": "tool_use", "id": "t2", "name": "read", "input": {}}]},
        {"role": "user", "content": [
            {"type": "tool_result", "tool_use_id": "t1", "content": "r" * 50_000},
            {"type": "tool_result", "tool_use_id": "t2", "content": "small"}]},
    ]


async def _reject(cid, iteration, **kw):
    """The provider refuses the request sent at ``iteration`` and the model
    ignores the notice: the turn is cut after PATIENCE more iterations."""
    if not await ah.on_rejection(cid, _refused_request(), iteration, REFUSAL, server_turn=True):
        return ah.Step()
    step = ah.Step()
    for i in range(iteration + 1, iteration + 1 + ah.PATIENCE):
        step = await _step(cid, i, 0.5, **kw)
    return step


# ── when nothing happens ──────────────────────────────────────────────────

async def test_an_interactive_turn_is_never_touched(env):
    _src, cid = env
    before = _chat_files()
    for iteration, pressure in ((0, 0.85), (1, 0.99)):
        step = await _step(cid, iteration, pressure, server_turn=False)
        assert (step.action, step.notice) == ("continue", "")
    assert _chat_files() == before
    # Control: the same pressures on a server-started turn do act.
    assert (await _step(cid, 0, 0.85)).notice == ah.NOTICE


async def test_server_turn_is_read_from_what_stream_chunks_reported(env):
    _src, cid = env
    hp.record_context_pressure(cid, 850, 1000)
    assert (await ah.at_iteration(cid, 0)).notice == ""
    sp.note_turn_files(cid, [], server_started=True)
    assert (await ah.at_iteration(cid, 0)).notice == ah.NOTICE


async def test_below_the_turn_start_ratio_and_when_disabled(env, monkeypatch):
    _src, cid = env
    assert (await _step(cid, 0, 0.79)).notice == ""
    monkeypatch.setenv("ZIYA_AUTO_HANDOFF", "0")
    assert (await _step(cid, 0, 0.99)).notice == ""
    assert (await _reject(cid, 1)).action == "continue"
    monkeypatch.delenv("ZIYA_AUTO_HANDOFF")
    assert (await _reject(cid, 1)).action == "handoff"


# ── notice, draft, handoff ────────────────────────────────────────────────

async def test_notice_once_then_handoff_when_the_draft_is_written(env):
    _src, cid = env
    calls = []
    first = await _step(cid, 0, 0.83, start_turn=start(calls))
    assert first.notice == ah.NOTICE and first.action == "continue"
    waiting = await _step(cid, 1, 0.85, start_turn=start(calls))
    assert (waiting.notice, waiting.action) == ("", "continue") and not calls

    _write_draft(cid)
    step = await _step(cid, 2, 0.86, start_turn=start(calls))
    assert step.action == "handoff"
    kid = step.continuation_id
    assert kid in step.text and "86%" in step.text
    assert calls == [(kid, {"kind": "auto_handoff", "sourceId": cid, "reason": "drafted"}, None)]

    await wait_done(kid)
    rec = _disk(B, kid)
    assert (rec["lineageKind"], rec["branchedFrom"], rec["lineageRootId"]) == ("handoff", cid, cid)
    assert rec["title"] == "Target (2)"
    assert rec["handoff"]["document"] == DRAFT
    assert rec["handoff"]["auto"]["sourceId"] == cid
    assert rec["handoff"]["auto"]["generation"] == 1
    trigger = rec["handoff"]["auto"]["trigger"]
    assert (trigger["by"], trigger["iteration"], trigger["reading"]) == ("turn_start", 0, 0.83)
    assert (trigger["cutReason"], trigger["cutIteration"], trigger["cutReading"]) == ("drafted", 2, 0.86)
    assert [m["role"] for m in rec["messages"]] == ["human", "assistant"]
    assert rec["messages"][0]["content"].startswith("[Ziya: automatic handoff.")
    assert rec["messages"][1]["content"] == "picking up"
    assert _disk(B, cid)["handedOffTo"] == kid
    # The source's transcript is untouched: nothing is summarised away.
    assert [m["id"] for m in _disk(B, cid)["messages"]] == ["h1", "a1", "hm"]
    # Once per turn.
    assert (await _step(cid, 5, 0.99)).action == "continue"


async def test_the_cut_names_the_reading_that_asked_for_the_handoff(env):
    """The draft is asked for at one reading and the turn is cut at a later
    one.  When they disagree the cut shows both, not just the later."""
    _src, cid = env
    first = await _step(cid, 0, 0.81)
    assert first.notice == ah.NOTICE
    _write_draft(cid)
    step = await _step(cid, 1, 0.90)
    assert step.action == "handoff"
    assert "asked for at 81%" in step.text and "90%" in step.text


@pytest.mark.parametrize("ended_by", ["draft", "patience"])
@pytest.mark.parametrize("low", [0.43, 0.62, 0.74])
async def test_a_turn_whose_reading_fell_is_not_handed_off(env, ended_by, low):
    """Reported twice: "nearly out of context (42%)", then "(43%)".  A draft
    being saved, or the patience count running out, cut the turn whatever
    the reading was by then.  Below the soft ratio less the margin the
    request is withdrawn and the conversation stays where it is."""
    _src, cid = env
    calls = []
    assert (await _step(cid, 0, 0.85, start_turn=start(calls))).notice == ah.NOTICE
    if ended_by == "draft":
        _write_draft(cid)
        at = 1
    else:
        at = ah.PATIENCE
    step = await _step(cid, at, low, start_turn=start(calls))
    assert step.action == "continue" and step.text == "" and not step.continuation_id
    assert step.notice == ah.WITHDRAWN.format(pct=int(low * 100))
    assert not calls and not _disk(B, cid).get("handedOffTo")
    # Said once, and the turn is not left armed.
    assert (await _step(cid, at + 1, low, start_turn=start(calls))).notice == ""
    # Positive control: the next turn is handed off when its reading
    # really is over the ratio, and the line then carries that reading.
    assert (await _step(cid, 0, 0.84, start_turn=start(calls))).notice == ah.NOTICE
    _write_draft(cid)
    cut = await _step(cid, 1, 0.86, start_turn=start(calls))
    assert cut.action == "handoff" and "86%" in cut.text


async def test_a_running_turn_is_never_cut_on_a_reading(env):
    """What a turn read and reasoned over does not survive a handoff, so no
    context reading ends a running turn.  Only the provider's refusal does."""
    _src, cid = env
    before = _chat_files()
    for iteration, pressure in ((1, 0.80), (2, 0.95), (3, 0.99), (4, 1.20)):
        step = await _step(cid, iteration, pressure)
        assert (step.notice, step.action) == ("", "continue")
    assert _chat_files() == before and cid not in ah._turns
    # Positive control: before the first model call the same reading asks.
    assert (await _step(cid, 0, 0.99)).notice == ah.NOTICE


async def test_every_cut_line_carries_a_reading_near_the_ratio(env):
    """The sentence and a low figure cannot appear together: whatever the
    readings do, a line that names a reading names only figures within five
    points of the turn-start ratio."""
    import re
    # Literal, not derived from the module: changing the default has to be
    # a decision made here too.
    assert ah.turn_start_ratio() == 0.80
    _src, cid = env
    printed = 0
    for later in (0.10, 0.43, 0.70, 0.74, 0.78, 0.86, 0.92, 0.99):
        ah._reset_for_tests()
        raw = _disk(B, cid)
        raw.pop("handedOffTo", None)
        raw.pop("handoffDraft", None)
        _write(B, cid, raw)
        assert (await _step(cid, 0, 0.82)).notice == ah.NOTICE
        _write_draft(cid)
        step = await _step(cid, 1, later)
        if step.action != "handoff":
            assert later < 0.75
            continue
        printed += 1
        figures = [int(n) for n in re.findall(r"(\d+)%", step.text)]
        assert figures and min(figures) >= 75, step.text
    assert printed == 4


def test_cut_text_with_one_reading_or_two_that_agree():
    kid = {"id": "k1", "title": "T (2)"}
    assert "(86% of the context window)" in ah.cut_text(kid, 0.86, 0.83)
    assert "(95% of the context window)" in ah.cut_text(kid, 0.95)
    assert "context window" not in ah.cut_text(kid, None)
    assert "folded" not in ah.cut_text(kid, 0.86, 0.83)


def test_cut_text_names_the_conversation_size_when_the_prompt_was_folded():
    kid = {"id": "k1", "title": "T (2)"}
    text = ah.cut_text(kid, 0.82, 0.81, unfolded=1.11)
    assert "(82% of the context window; 111% before older tool output was folded)" in text
    # A gap below the visible threshold, or an unfolded figure that is not
    # larger, says nothing.
    assert "folded" not in ah.cut_text(kid, 0.82, None, unfolded=0.83)
    assert "folded" not in ah.cut_text(kid, 0.82, None, unfolded=0.5)
    both = ah.cut_text(kid, 0.42, 0.85, unfolded=1.11)
    assert "asked for at 85%" in both and "111% before older tool output" in both


async def test_the_cut_reads_the_unfolded_size_from_the_fold_savings(env):
    """Seam: at the cut, the line carries what the fold gate recorded for
    this conversation, not only the reading the caller passed."""
    from app.utils import tool_history_rewrite as thr
    _src, cid = env
    thr.clear_fold_savings()
    try:
        assert (await _step(cid, 0, 0.85)).notice == ah.NOTICE
        _write_draft(cid)
        # 850k billed on 2.55M chars (3 chars/token); folds saved 600k chars.
        hp.record_context_pressure(cid, 850_000, 1_000_000, chars=2_550_000)
        thr.record_fold_savings(cid, 600_000)
        expected = int(hp.get_handoff_pressure(cid) * 100)
        assert expected > 87
        step = await _step(cid, 1, 0.85)
        assert step.action == "handoff"
        assert f"{expected}% before older tool output was folded" in step.text
    finally:
        thr.clear_fold_savings()


async def test_a_draft_older_than_the_notice_does_not_end_the_turn(env):
    _src, cid = env
    _write_draft(cid, "## State\nfrom long ago")
    raw = _disk(B, cid)
    raw["handoffDraft"]["updatedAt"] -= 60_000
    _write(B, cid, raw)
    assert (await _step(cid, 0, 0.82)).notice == ah.NOTICE
    assert (await _step(cid, 1, 0.83)).action == "continue"


async def test_ignored_notice_is_forced_after_patience_with_a_harness_document(env):
    _src, cid = env
    assert (await _step(cid, 0, 0.81)).notice == ah.NOTICE
    for i in range(1, ah.PATIENCE):
        assert (await _step(cid, i, 0.82)).action == "continue"
    step = await _step(cid, ah.PATIENCE, 0.82)
    assert step.action == "handoff"
    rec = _disk(B, step.continuation_id)
    assert rec["handoff"]["auto"]["reason"] == "forced"
    assert f'chat_read(chat_id="{cid}", turn_start=-1' in rec["handoff"]["document"]
    assert "written by the harness" in rec["messages"][0]["content"]


# ── the provider refuses a request mid-turn ───────────────────────────────

async def test_a_refused_request_sheds_its_results_and_asks_for_the_draft(env):
    _src, cid = env
    conv = _refused_request()
    assert await ah.on_rejection(cid, conv, 7, REFUSAL, server_turn=True) is True
    blocks = conv[-1]["content"]
    assert blocks[0]["tool_use_id"] == "t1" and "50,000 characters" in blocks[0]["content"]
    assert "r" * 100 not in str(conv)
    assert (blocks[1]["tool_use_id"], blocks[1]["content"]) == ("t2", "small")
    assert "refused" in blocks[-1]["text"] and "handoff_write" in blocks[-1]["text"]
    assert conv[1]["content"][0]["id"] == "t1"            # the calls are still paired
    # Once per turn: a second refusal is left to end the turn.
    assert await ah.on_rejection(cid, _refused_request(), 8, REFUSAL, server_turn=True) is False

    # The cut does not depend on the reading, which fell when results went.
    assert (await _step(cid, 8, 0.31)).action == "continue"
    _write_draft(cid)
    step = await _step(cid, 9, 0.31)
    assert step.action == "handoff"
    assert "refused" in step.text and "%" not in step.text
    rec = _disk(B, step.continuation_id)
    assert rec["handoff"]["document"] == DRAFT
    trigger = rec["handoff"]["auto"]["trigger"]
    assert (trigger["by"], trigger["iteration"], trigger["shedChars"]) == ("rejection", 7, 50_000)
    assert trigger["cutReason"] == "drafted" and "1003527" in trigger["error"]


async def test_a_refusal_handled_here_is_not_rescued_a_second_time(env):
    _src, cid = env
    hp.record_context_overflow(cid, REFUSAL, 1_000_000)        # as the executor does first
    assert await ah.on_rejection(cid, _refused_request(), 3, REFUSAL, server_turn=True)
    assert await ah.after_turn(cid, None, server_turn=True, start_turn=start()) is None
    # A second refusal in the turn ends it, and that one is rescued.
    hp.record_context_overflow(cid, REFUSAL, 1_000_000)
    assert not await ah.on_rejection(cid, _refused_request(), 4, REFUSAL, server_turn=True)
    child = await ah.after_turn(cid, None, server_turn=True, start_turn=start())
    assert child["handoff"]["auto"]["reason"] == "overflow"


async def test_a_refusal_that_cannot_be_handled_changes_nothing(env):
    _src, cid = env
    tiny = [{"role": "user", "content": "go"}, {"role": "assistant", "content": "x"},
            {"role": "user", "content": [
                {"type": "tool_result", "tool_use_id": "t", "content": "tiny"}]}]
    for kw, conv, iteration in (
            ({"server_turn": False}, _refused_request(), 3),                    # a person's turn
            ({"server_turn": True, "background": True}, _refused_request(), 3),
            ({"server_turn": True}, _refused_request(), 0),                     # the replay itself
            ({"server_turn": True}, tiny, 3)):                                  # nothing to remove
        before = copy.deepcopy(conv)
        assert await ah.on_rejection(cid, conv, iteration, REFUSAL, **kw) is False
        assert conv == before
    assert cid not in ah._turns
    assert await ah.on_rejection(cid, _refused_request(), 3, REFUSAL, server_turn=True) is True


def test_shedding_covers_the_other_provider_formats():
    big = "r" * 9_000
    openai = [{"role": "assistant", "content": None, "tool_calls": [{"id": "c1"}]},
              {"role": "tool", "tool_call_id": "c1", "content": big}]
    converse = [{"role": "assistant", "content": [{"toolUse": {"toolUseId": "c1"}}]},
                {"role": "user", "content": [
                    {"toolResult": {"toolUseId": "c1", "content": [{"text": big}]}}]}]
    earlier = [{"role": "user", "content": [
                   {"type": "tool_result", "tool_use_id": "t0", "content": big}]},
               {"role": "assistant", "content": "done"},
               {"role": "user", "content": "next"}]
    assert ah.shed_latest_tool_results(openai) == [9_000]
    assert openai[1]["tool_call_id"] == "c1" and big not in openai[1]["content"]
    assert ah.shed_latest_tool_results(converse) == [9_000]
    assert converse[1]["content"][0]["toolResult"]["toolUseId"] == "c1"
    # Results from before the last reply were in the accepted prompt: kept.
    assert ah.shed_latest_tool_results(earlier) == [] and earlier[0]["content"][0]["content"] == big


# ── the role moves ────────────────────────────────────────────────────────

async def test_continuation_of_a_child_answers_to_the_childs_spawner(env):
    _src, parent = env
    _out, (c1, c2) = await _spawn_reporting(parent)
    raw = _disk(B, c1)
    raw["researchContext"] = {"parentRigor": "exhaustive"}
    _write(B, c1, raw)

    step = await _reject(c1, 3)
    kid = step.continuation_id
    assert step.action == "handoff"
    await wait_done(kid)
    rec = _disk(B, kid)
    assert rec["spawnedBy"] == parent
    assert rec["researchContext"] == {"parentRigor": "exhaustive"}
    assert "Pursue direction one." in rec["handoff"]["auto"]["assignment"]
    assert "Pursue direction one." in rec["messages"][0]["content"]
    assert 'chat_post(chat_id="parent"' in rec["messages"][0]["content"]
    # Same depth as the conversation it replaced.
    load = lambda cid: (sp._load(cid) or (None, None))[1]     # noqa: E731
    assert sp.spawn_depth(rec, load) == sp.spawn_depth(_disk(B, c1), load) == 1

    # The parent's join waits on the continuation, in the same position.
    assert list(sj._joins[parent].children) == [kid, c2]
    out = await cp.post_to_chat(kid, "parent", "what I found", "context")
    assert out["join"] == {"reported": 1, "total": 2}
    assert any((m.get("peerPost") or {}).get("fromChatId") == kid
               for m in _disk(B, parent)["messages"])

    woke = []

    async def wake(join, notice, final):
        woke.append((join.parent_id, notice, final))
    sj.note_report(c2, parent)
    assert await sj.tick(active_ids=lambda: [], wake=wake) == [parent]
    assert woke[0][2] is True and "2 of 2 reported" in woke[0][1]
    assert "Direction one (2)" in woke[0][1]


async def test_a_running_continuation_keeps_the_parent_waiting(env):
    _src, parent = env
    _out, (c1, _c2) = await _spawn_reporting(parent)
    step = await _reject(c1, 3, start_turn=start(fail=False))
    woke = []

    async def wake(join, notice, final):
        woke.append(final)
    # c1 itself has finished; only the continuation's turn holds the join.
    async def no_poke(cid, cause, text, mode):
        pass
    assert await sj.tick(active_ids=lambda: [step.continuation_id], wake=wake,
                         poke=no_poke) == []
    assert sj.pending(parent) and not woke


async def test_the_sources_children_report_to_the_continuation(env):
    _src, parent = env
    _out, (c1, c2) = await _spawn_reporting(parent)
    calls = []
    step = await _reject(parent, 2, start_turn=start(calls))
    kid = step.continuation_id
    assert step.action == "handoff"
    await wait_done(kid)

    assert not sj.pending(parent) and sj.pending(kid)
    assert list(sj._joins[kid].children) == [c1, c2]
    first = _disk(B, kid)["messages"][0]["content"]
    assert "It was waiting on 2 child conversation(s)" in first
    assert "spawnedBy" not in _disk(B, kid)

    out = await cp.post_to_chat(c1, "parent", "c1 findings", "context")
    assert out["join"] == {"reported": 1, "total": 2}
    posts = lambda cid: [m for m in _disk(B, cid)["messages"]            # noqa: E731
                         if (m.get("peerPost") or {}).get("fromChatId") == c1]
    assert len(posts(kid)) == 1 and not posts(parent)


async def test_a_report_addressed_to_the_old_id_is_still_counted(env):
    _src, parent = env
    _out, (c1, _c2) = await _spawn_reporting(parent)
    step = await _reject(parent, 2)
    out = await cp.post_to_chat(c1, parent, "sent to the old id", "context")
    assert out["join"] == {"reported": 1, "total": 2}
    assert sj.pending(step.continuation_id)


# ── reports are not left behind ───────────────────────────────────────────

def _reports(cid, source):
    return [(i, m) for i, m in enumerate(_disk(B, cid)["messages"])
            if (m.get("peerPost") or {}).get("fromChatId") == source]


def _running_turn(cid, turn_id="T1"):
    raw = _disk(B, cid)
    raw["messages"].append({"id": f"a-{turn_id}", "role": "assistant", "content": "working",
                            "turnStatus": "streaming", "serverTurn": {"turnId": turn_id}})
    _write(B, cid, raw)


async def test_a_report_the_source_never_read_goes_to_the_continuation(env):
    """It arrived while the source's turn was running; the source's model
    never saw it and the continuation starts from an empty transcript."""
    _src, parent = env
    _out, (c1, _c2) = await _spawn_reporting(parent)
    _running_turn(parent)
    await cp.post_to_chat(c1, "parent", "c1 found the cause", "context")
    step = await _reject(parent, 2)
    kid = step.continuation_id
    assert step.action == "handoff"
    await wait_done(kid)
    rec = _disk(B, kid)
    assert rec["messages"][0]["content"].startswith("[Ziya: automatic handoff.")
    assert "never read them" in rec["messages"][0]["content"]
    carried = _reports(kid, c1)
    assert len(carried) == 1 and "c1 found the cause" in carried[0][1]["content"]
    assert carried[0][0] == 1                      # directly after the instruction
    # The continuation's turn was sent it: the answer follows the report.
    assert rec["messages"][-1]["role"] == "assistant"
    assert not rec["handoff"]["auto"]["reports"]


async def test_a_report_the_source_read_is_located_for_every_later_segment(env):
    _src, parent = env
    _out, (c1, _c2) = await _spawn_reporting(parent)
    await cp.post_to_chat(c1, "parent", "c1 found the cause", "context")
    (at, _m), = _reports(parent, c1)
    _running_turn(parent)                           # the turn that replayed it
    kid = (await _reject(parent, 2)).continuation_id
    await wait_done(kid)
    rec = _disk(B, kid)
    call = f'chat_read(chat_id="{parent}", message_start={at}, message_end={at}'
    assert call in rec["messages"][0]["content"]
    assert not _reports(kid, c1)
    assert [e["chatId"] for e in rec["handoff"]["auto"]["reports"]] == [parent]
    # A second handoff still names where it is.
    ah._reset_for_tests()
    kid2 = (await _reject(kid, 1)).continuation_id
    assert kid2 and call in _disk(B, kid2)["messages"][0]["content"]


async def test_a_post_to_the_old_id_is_written_where_the_role_is(env):
    _src, parent = env
    _out, (c1, _c2) = await _spawn_reporting(parent)
    kid = (await _reject(parent, 2)).continuation_id
    await wait_done(kid)
    out = await cp.post_to_chat(c1, parent, "sent to the old id", "context")
    assert out["target"]["conversationId"] == kid
    assert len(_reports(kid, c1)) == 1 and not _reports(parent, c1)


async def test_a_report_that_lands_while_the_continuation_starts_is_moved(env):
    _src, parent = env
    _out, (c1, _c2) = await _spawn_reporting(parent)

    async def slow_start(kid, trigger, mode):
        turn = await start()(kid, trigger, mode)
        cp._write_post(c1, parent, "arrived mid-handoff", "context")   # before the role moves
        return turn
    kid = (await _reject(parent, 2, start_turn=slow_start)).continuation_id
    await wait_done(kid)
    moved = _reports(kid, c1)
    assert len(moved) == 1 and "arrived mid-handoff" in moved[0][1]["content"]


def test_unread_reports_past_the_carry_limit_are_located_instead():
    big = "x" * (ah.CARRY_MAX_CHARS - 10)
    post = lambda i, text: {"id": f"p{i}", "role": "peer", "content": text,       # noqa: E731
                            "peerPost": {"fromChatId": f"c{i}", "fromTitle": f"C{i}"}}
    rec = {"id": "S", "messages": [post(1, big), post(2, "y" * 100)]}
    carried, index, known = ah.reports_for(rec)
    assert [m["id"] for m in carried] == ["p1"] and known == {"p1", "p2"}
    assert [(e["postId"], e["read"], e["messageIndex"]) for e in index] == [("p2", False, 1)]
    text = ah.instruction_text(rec, "forced", "", False, [], carried=carried, earlier=index)
    assert "(never read by any segment)" in text
    # A join notice names the record itself and is not a report.
    notice = {"id": "n", "role": "peer", "content": "n", "peerPost": {"fromChatId": "S"}}
    assert ah.reports_for({"id": "S", "messages": [notice]}) == ([], [], set())


async def test_the_supervisor_recovers_reports_stranded_by_an_earlier_handoff(env):
    """A chain made before reports were carried: one report the source read,
    one written to the old record after the role had moved.  Seam: a
    supervisor pass, not a direct call."""
    from app.utils import spawn_supervisor as sup
    _src, parent = env
    _out, (c1, c2) = await _spawn_reporting(parent)
    await cp.post_to_chat(c1, "parent", "c1 found the cause", "context")
    (at, _m), = _reports(parent, c1)
    _running_turn(parent)
    kid = (await _reject(parent, 2)).continuation_id
    await wait_done(kid)
    raw = _disk(B, kid)                              # as the old code left it
    raw["handoff"]["auto"].pop("reports")
    _write(B, kid, raw)
    cp._write_post(c2, parent, "c2: stranded in the old segment", "context")
    assert not _reports(kid, c2)                     # control: stranded

    async def no_wake(join, notice, final):
        pass

    async def no_poke(cid, cause, text, mode):
        pass
    r = await sup.run_pass(active_ids=lambda: [kid], wake=no_wake, poke=no_poke,
                           judge=sup.no_judge)
    assert r["recovered"] == [kid]
    rec = _disk(B, kid)
    (_i, moved), = _reports(kid, c2)
    assert "stranded in the old segment" in moved["content"]
    notice = next(m for m in rec["messages"] if m.get(ah.RECOVERED_FLAG))
    assert f'chat_read(chat_id="{parent}", message_start={at}, message_end={at}' in notice["content"]
    assert [e["chatId"] for e in rec["handoff"]["auto"]["reports"]] == [parent]
    # The notice is not itself a report, and a second look finds nothing.
    assert ah.recover_stranded(kid) == {"carried": 0, "located": 0}
    assert (await sup.run_pass(active_ids=lambda: [kid], wake=no_wake, poke=no_poke,
                               judge=sup.no_judge))["recovered"] == []
    # A conversation that continues nothing is untouched.
    assert ah.recover_stranded(c1) == {"carried": 0, "located": 0}


async def test_a_handoff_the_user_committed_is_not_followed(env):
    _src, parent = env
    _out, (c1, _c2) = await _spawn_reporting(parent)
    raw = _disk(B, parent)
    raw["handedOffTo"] = c1                 # any record with no handoff.auto
    _write(B, parent, raw)
    assert cp._spawner_of(c1) == parent


# ── refusals: nothing is created ──────────────────────────────────────────

async def test_a_drafter_is_not_handed_off(env):
    _src, cid = env
    raw = _disk(B, cid)
    raw["handoffDraftFor"] = "some-other-conversation"
    _write(B, cid, raw)
    before = _chat_files()
    assert (await _reject(cid, 4)).action == "continue"
    assert _chat_files() == before


async def test_a_continuation_that_has_done_nothing_is_not_handed_off_again(env):
    _src, cid = env

    async def never_runs(_cid, _trigger, _mode):
        return "turn"
    kid = (await _reject(cid, 2, start_turn=never_runs)).continuation_id
    assert kid and len(_disk(B, kid)["messages"]) == 1
    before = _chat_files()
    assert (await _step(kid, 0, 0.99)).action == "continue"
    assert _chat_files() == before
    # Control: once it has worked through an iteration, it is.
    ah._reset_for_tests()
    again = await _reject(kid, 1)
    assert again.action == "handoff"
    assert _disk(B, again.continuation_id)["handoff"]["auto"]["generation"] == 2
    assert _disk(B, again.continuation_id)["title"] == "Target (3)"


async def test_a_continuation_that_cannot_start_leaves_everything_as_it_was(env):
    _src, parent = env
    _out, (c1, c2) = await _spawn_reporting(parent)
    before, record = _chat_files(), _disk(B, c1)
    step = await _reject(c1, 3, start_turn=start(fail=True))
    assert step.action == "continue"
    assert _chat_files() == before and _disk(B, c1) == record
    assert list(sj._joins[parent].children) == [c1, c2]


# ── the provider rejected the prompt ──────────────────────────────────────

async def test_after_turn_continues_only_after_a_rejection(env):
    _src, cid = env
    assert await ah.after_turn(cid, None, server_turn=True, start_turn=start()) is None
    assert await ah.after_turn(cid, "throttled", server_turn=True, start_turn=start()) is None
    hp.record_context_overflow(cid, "prompt is too long: 1200 tokens > 1000 maximum", 1000)
    assert await ah.after_turn(cid, None, server_turn=False, start_turn=start()) is None
    hp.record_context_overflow(cid, "prompt is too long: 1200 tokens > 1000 maximum", 1000)
    child = await ah.after_turn(cid, None, server_turn=True, start_turn=start())
    assert child["handoff"]["auto"]["reason"] == "overflow"
    assert _disk(B, cid)["handedOffTo"] == child["id"]
    # Asked once per rejection.
    assert await ah.after_turn(cid, None, server_turn=True, start_turn=start()) is None


async def test_the_server_turn_writer_rescues_a_rejected_turn(env, monkeypatch):
    """Seam: a real server turn whose stream ends with a rejection recorded
    leaves a running continuation, started while the source still counts as
    running (so a join watching the source never sees neither)."""
    _src, cid = env
    raw = _disk(B, cid)
    raw["messages"].append({"id": "h9", "role": "human", "content": "go on", "timestamp": 9})
    _write(B, cid, raw)
    source_active = []

    async def starter(kid, trigger, mode):
        source_active.append(relay.status(cid)["active"])
        return await start()(kid, trigger, mode)
    monkeypatch.setattr(ah, "_default_start", starter)

    def make(body):
        async def gen():
            sp.note_turn_files(cid, [], server_started=True)   # as stream_chunks does
            yield text("working")
            hp.record_context_overflow(cid, "prompt is too long: 1200 tokens > 1000 maximum", 1000)
            yield DONE
        return gen()

    await st.start_server_turn(cid, {"kind": "spawn"}, stream_factory=make, resolve_model=resolve)
    await wait_done(cid)
    kid = _disk(B, cid).get("handedOffTo")
    assert kid and source_active == [True]
    await wait_done(kid)
    assert _disk(B, kid)["handoff"]["auto"]["reason"] == "overflow"
    assert _disk(B, kid)["messages"][-1]["content"] == "picking up"


async def test_a_server_turn_that_was_not_rejected_is_left_alone(env, monkeypatch):
    _src, cid = env
    raw = _disk(B, cid)
    raw["messages"].append({"id": "h9", "role": "human", "content": "go on", "timestamp": 9})
    _write(B, cid, raw)
    monkeypatch.setattr(ah, "_default_start", start())
    before = _chat_files()

    def make(body):
        async def gen():
            sp.note_turn_files(cid, [], server_started=True)
            yield text("done")
            yield DONE
        return gen()
    await st.start_server_turn(cid, {"kind": "spawn"}, stream_factory=make, resolve_model=resolve)
    await wait_done(cid)
    assert _chat_files() == before and not _disk(B, cid).get("handedOffTo")


# ── the executor calls it ─────────────────────────────────────────────────

def test_the_streaming_executor_asks_before_each_model_call():
    """The check runs inside the iteration loop and its 'handoff' verdict
    ends the turn.  Fails until the executor diff is applied."""
    from app.streaming_tool_executor import StreamingToolExecutor
    src = inspect.getsource(StreamingToolExecutor._stream_with_tools_impl)
    loop = src[src.index("for iteration in range(max_iterations):"):]
    # The call also passes background= (tests/test_background_turn_shared_state.py).
    assert "auto_handoff.at_iteration(" in loop
    call = loop.index("auto_handoff.at_iteration(")
    assert "conversation_id, iteration" in loop[call:call + 120]
    after = loop[call:call + 1500]
    assert "_auto_step.action == 'handoff'" in after and "'stream_end'" in after
    assert "_auto_step.notice" in after


def test_the_streaming_executor_hands_a_refused_request_to_on_rejection():
    """A CONTEXT_LIMIT error goes to on_rejection before it is surfaced, and
    a True answer re-sends.  Fails until the executor diff is applied."""
    from app.streaming_tool_executor import StreamingToolExecutor
    src = inspect.getsource(StreamingToolExecutor._stream_with_tools_impl)
    assert "auto_handoff.on_rejection(" in src
    call = src.index("auto_handoff.on_rejection(")
    assert "conversation_id, conversation, iteration" in src[call:call + 160]
    # The call sits in the CONTEXT_LIMIT check, after the in-place recovery
    # (overflow_resend.recover) has declined.
    check = src.rindex("if stream_event.error_type == ErrorType.CONTEXT_LIMIT:", 0, call)
    assert src[check:call].count("if stream_event.error_type ==") == 1
    assert check < src.index("overflow_resend.recover_async(") < call
    after = src[call:call + 1000]
    assert "thinking_signature_retry_pending = True" in after
    assert after.index("break") < after.index("non_retryable_error_surfaced = True")
