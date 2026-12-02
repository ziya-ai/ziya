"""Spawn-tree supervisor (app/utils/spawn_supervisor.py,
design/spawn-supervisor.md).

A tree of chat_spawn(report=true) conversations has to finish with nobody
watching: a child that died is restarted, one that went quiet is reminded,
one that cannot be recovered is failed with a reason its parent is told, a
wake that fails is retried, and the state survives the server.

Real records under a temp ZIYA_HOME, the real relay and the real server
turn; only the model stream (and, where a test is about timing, the clock)
is replaced.
"""
import asyncio
import json
import os

import pytest

import app.agents.chat_turn_relay as relay
from app.agents import chat_turn_store
from app.utils import chat_post as cp
from app.utils import chat_spawn as sp
from app.utils import server_turn as st
from app.utils import spawn_join as sj
from app.utils import spawn_supervisor as sup

from tests.test_chat_spawn import ITEMS, _ask, spawn, starter  # noqa: F401
from tests.test_server_turn import (  # noqa: F401 -- env is a fixture
    B, DONE, _disk, _write, env, factory, resolve, sse, text, wait_done,
)

T0 = 1_000_000.0
ERR = [text("partial"), sse({"error": "boom"}), DONE]


@pytest.fixture(autouse=True)
def _clean(monkeypatch):
    monkeypatch.delenv("ZIYA_SPAWN_SUPERVISOR", raising=False)
    sp._reset_for_tests()
    yield
    sp._reset_for_tests()


async def _tree(parent, items=ITEMS, **kw):
    """``parent`` with reporting children whose first turns have ended."""
    _ask(parent)
    out = await spawn(parent, items, report=True, watch_join=False, **kw)
    ids = [c["conversationId"] for c in out["children"]]
    for cid in ids:
        if not any(c.get("turnError") for c in out["children"]):
            await wait_done(cid)
    return ids


def _real_poke(frames=None, calls=None):
    """The default poke with the model stream replaced."""
    async def poke(cid, cause, body, mode):
        if calls is not None:
            calls.append((cid, cause))
        mid = sj._write_notice(cid, body, title=sup.NOTICE_TITLE, flag=sup.NOTICE_FLAG)
        await st.start_server_turn(
            cid, {"kind": "supervisor", "cause": cause, "messageId": mid},
            stream_factory=factory(frames or [text("carried on"), DONE], {}),
            resolve_model=resolve, research_mode=mode)
    return poke


def _recorder():
    calls = []

    async def poke(cid, cause, body, mode):
        calls.append((cid, cause, body))
    return calls, poke


async def _wake(join, notice, final):
    pass


def _log_actions(root):
    return [json.loads(line)["action"] for line in
            sup._log_path(root).read_text().splitlines()]


# ── a child that died is restarted ────────────────────────────────────────

async def test_a_child_whose_turn_errored_is_restarted_not_settled(env):
    _src, parent = env
    (one,) = await _tree(parent, ITEMS[:1], start_turn=starter(ERR))
    assert _disk(B, one)["messages"][-1]["turnStatus"] == "error"
    calls, woken = [], []

    async def wake(join, notice, final):
        woken.append(notice)

    # Seen, but a died node waits out its first delay.
    r = await sup.run_pass(now=T0, wake=wake, poke=_real_poke(calls=calls), judge=sup.no_judge)
    assert r["poked"] == [] and r["woken"] == [] and sj.pending(parent)
    r = await sup.run_pass(now=T0 + sup.DIED_DELAYS[0] - 1, wake=wake,
                           poke=_real_poke(calls=calls), judge=sup.no_judge)
    assert r["poked"] == []
    r = await sup.run_pass(now=T0 + sup.DIED_DELAYS[0], wake=wake,
                           poke=_real_poke(calls=calls), judge=sup.no_judge)
    assert r["poked"] == [one] and calls == [(one, "died")]
    await wait_done(one)

    msgs = _disk(B, one)["messages"]
    notice = next(m for m in msgs if m.get(sup.NOTICE_FLAG))
    assert notice["role"] == "peer" and "ended with an error (boom)" in notice["content"]
    assert "Restart 1 of 3" in notice["content"]
    assert 'chat_post(chat_id="parent"' in notice["content"]
    assert msgs[-1]["serverTurn"]["kind"] == "supervisor"
    assert msgs[-1]["turnStatus"] == "complete" and "carried on" in msgs[-1]["content"]
    assert woken == [] and sj.pending(parent)          # not settled by dying

    # It reports from the restarted turn; only then is the parent resumed.
    await cp.post_to_chat(one, "parent", "found it", "context")
    r = await sup.run_pass(now=T0 + 100, wake=wake, poke=_real_poke(calls=calls),
                           judge=sup.no_judge)
    assert r["woken"] == [parent] and "1 of 1 reported" in woken[0]
    assert len(calls) == 1


async def test_a_child_whose_turn_never_started_is_restarted(env):
    _src, parent = env
    _ask(parent)

    async def failing(cid, trig):
        raise RuntimeError("no model")
    out = await spawn(parent, ITEMS[:1], report=True, watch_join=False, start_turn=failing)
    one = out["children"][0]["conversationId"]
    calls, poke = _recorder()
    await sup.run_pass(now=T0, wake=_wake, poke=poke, judge=sup.no_judge)
    r = await sup.run_pass(now=T0 + sup.DIED_DELAYS[0], wake=_wake, poke=poke,
                           judge=sup.no_judge)
    assert r["poked"] == [one] and calls[0][1] == "died"
    assert "did not start" in calls[0][2]


async def test_the_default_poke_writes_the_notice_and_starts_a_server_turn(env, monkeypatch):
    _src, parent = env
    (one,) = await _tree(parent, ITEMS[:1])
    started = {}

    async def fake_start(cid, trigger=None, **kw):
        started.update(cid=cid, trigger=trigger, kw=kw)
        return "turn-x"
    monkeypatch.setattr(st, "start_server_turn", fake_start)
    r = await sup.run_pass(now=T0, wake=_wake, judge=sup.no_judge)
    assert r["poked"] == [one]
    assert started["cid"] == one and started["trigger"]["kind"] == "supervisor"
    assert started["trigger"]["cause"] == "unreported" and "research_mode" in started["kw"]
    notice = next(m for m in _disk(B, one)["messages"] if m.get(sup.NOTICE_FLAG))
    assert started["trigger"]["messageId"] == notice["id"]
    assert not notice.get("spawnJoin")


# ── a child that went quiet is reminded, then failed ──────────────────────

async def test_an_unreported_child_is_reminded_then_failed_and_the_parent_is_told_why(env):
    _src, parent = env
    one, two = await _tree(parent)
    sj.note_report(one, parent)
    calls, poke = _recorder()
    woken = []

    async def wake(join, notice, final):
        woken.append(notice)

    now = T0
    for n in range(sup.MAX_POKES):
        r = await sup.run_pass(now=now, wake=wake, poke=poke, judge=sup.no_judge)
        assert r["poked"] == ([two] if n == 0 else []), n   # the first reminder is immediate
        now += sup.NUDGE_DELAYS[min(n + 1, len(sup.NUDGE_DELAYS) - 1)]
        if n:
            r = await sup.run_pass(now=now, wake=wake, poke=poke, judge=sup.no_judge)
            assert r["poked"] == [two], n
        assert woken == [] and sj.pending(parent)
    assert [c[1] for c in calls] == ["unreported"] * sup.MAX_POKES
    assert "Reminder 3 of 3" in calls[-1][2]

    # The reminders are spent: failed, with the reason, and the join completes.
    r = await sup.run_pass(now=now + 1, wake=wake, poke=poke, judge=sup.no_judge)
    assert r["failed"] == [two] and r["woken"] == [parent]
    assert len(calls) == sup.MAX_POKES
    assert "all 2 have finished; 1 of 2 reported" in woken[0]
    assert "did not deliver (did not report after 3 reminder(s))" in woken[0]
    assert "start a replacement with chat_spawn" in woken[0]


async def test_a_child_a_person_stopped_is_not_restarted(env):
    _src, parent = env
    (one,) = await _tree(parent, ITEMS[:1])
    raw = _disk(B, one)
    raw["messages"][-1]["turnStatus"] = "stopped"
    _write(B, one, raw)
    calls, poke = _recorder()
    woken = []

    async def wake(join, notice, final):
        woken.append(notice)
    r = await sup.run_pass(now=T0, wake=wake, poke=poke, judge=sup.no_judge)
    assert calls == [] and r["failed"] == [one] and r["woken"] == [parent]
    assert "did not deliver (stopped by the user)" in woken[0]


async def test_a_child_out_of_context_with_no_continuation_is_failed_not_restarted(env):
    _src, parent = env
    (one,) = await _tree(parent, ITEMS[:1])
    raw = _disk(B, one)
    raw["messages"][-1].update(turnStatus="error", turnError="prompt is too long: 250000 tokens")
    _write(B, one, raw)
    assert sup.classify(sup._outcome_sync(one))[0] == "overflow"
    calls, poke = _recorder()
    r = await sup.run_pass(now=T0, wake=_wake, poke=poke, judge=sup.no_judge)
    assert calls == [] and r["failed"] == [one]
    # Control: an ordinary error is restartable; an outage (throttling, an
    # expired credential) is probed without spending a restart
    # (tests/test_spawn_supervisor_credential_lapse.py).
    assert sup.classify({"status": "error", "error": "boom"})[0] == "died"
    assert sup.classify({"status": "error", "error": "throttled"})[0] == "infra"


async def test_switched_off_a_silent_child_settles_at_once_as_before(env, monkeypatch):
    monkeypatch.setenv("ZIYA_SPAWN_SUPERVISOR", "0")
    _src, parent = env
    await _tree(parent)
    calls, poke = _recorder()
    woken = []

    async def wake(join, notice, final):
        woken.append(notice)
    r = await sup.run_pass(now=T0, wake=wake, poke=poke, judge=sup.no_judge)
    assert calls == [] and r["woken"] == [parent]
    assert "0 of 2 reported" in woken[0] and "finished without reporting" in woken[0]


# ── a hung turn ───────────────────────────────────────────────────────────

async def test_a_quiet_turn_is_cancelled_and_one_held_in_a_tool_call_is_not(env):
    _src, parent = env
    one, two = await _tree(parent)
    cancelled = []

    async def cancel(cid):
        cancelled.append(cid)
        return True
    idle = {one: (sup.HUNG_S, False), two: (sup.HUNG_S * 10, True),
            parent: (sup.HUNG_S - 1, False)}
    r = await sup.run_pass(now=T0, active_ids=lambda: [one, two, parent], wake=_wake,
                           cancel=cancel, idle=idle.get, judge=sup.no_judge)
    assert cancelled == [one] and r["cancelled"] == [one]


async def test_a_cancelled_hung_turn_is_recorded_interrupted_so_it_is_restarted(env):
    """The seam: the supervisor's cancel must not read as a person's Stop,
    which is never restarted."""
    _src, parent = env
    gate = asyncio.Event()
    _ask(parent)
    out = await spawn(parent, ITEMS[:1], report=True, watch_join=False,
                      start_turn=starter([text("working"), text("more"), DONE],
                                         gate=gate, gate_after=1))
    one = out["children"][0]["conversationId"]
    await asyncio.sleep(0.05)
    info = relay.idle_info(one)
    assert info is not None and info[1] is False and 0 <= info[0] < 5
    assert relay.idle_info(parent) is None             # no server turn running there

    assert await sup._default_cancel(one) is True
    await wait_done(one)
    assert _disk(B, one)["messages"][-1]["turnStatus"] == "interrupted"
    assert sup.classify(sup._outcome_sync(one))[0] == "died"
    # Control: a person's stop is "stopped", which is terminal.
    assert sup.classify({"status": "stopped", "error": ""})[0] == "stopped"


async def test_a_tool_hold_shows_as_held(env):
    _src, parent = env
    gate = asyncio.Event()
    _ask(parent)
    out = await spawn(parent, ITEMS[:1], report=True, watch_join=False,
                      start_turn=starter([text("working"), DONE], gate=gate, gate_after=1))
    one = out["children"][0]["conversationId"]
    await asyncio.sleep(0.02)
    async with relay.held(one, "tool:t1"):
        assert relay.idle_info(one)[1] is True
    assert relay.idle_info(one)[1] is False
    gate.set()
    await wait_done(one)
    assert relay.idle_info(one) is None


# ── a wake that fails ─────────────────────────────────────────────────────

async def test_a_wake_that_raises_is_retried_and_the_join_stays_open(env):
    _src, parent = env
    one, two = await _tree(parent)
    sj.note_report(one, parent)
    sj.note_report(two, parent)
    attempts = []

    async def wake(join, notice, final):
        attempts.append(notice)
        if len(attempts) == 1:
            raise RuntimeError("no model")
    r = await sup.run_pass(now=T0, wake=wake, judge=sup.no_judge)
    assert r["woken"] == [] and sj.pending(parent) and len(attempts) == 1
    # Not before its delay.
    r = await sup.run_pass(now=T0 + sup.WAKE_DELAYS[0] - 1, wake=wake, judge=sup.no_judge)
    assert r["woken"] == [] and len(attempts) == 1
    r = await sup.run_pass(now=T0 + sup.WAKE_DELAYS[0], wake=wake, judge=sup.no_judge)
    assert r["woken"] == [parent] and not sj.pending(parent)
    assert "wake_failed" in _log_actions(parent) and "woken" in _log_actions(parent)


async def test_a_parent_that_can_never_be_resumed_fails_upward(env, monkeypatch):
    _src, parent = env
    child, other = await _tree(parent)
    sj.note_report(other, parent)
    out = await spawn(child, [{"title": "Deeper", "instruction": "dig"}],
                      report=True, watch_join=False)
    grand = out["children"][0]["conversationId"]
    await wait_done(grand)
    sj.note_report(grand, child)
    woken = []

    async def wake(join, notice, final):
        if join.parent_id == child:
            raise RuntimeError("record unreadable")
        woken.append((join.parent_id, notice))
    now = T0
    for _ in range(sup.MAX_WAKES):
        await sup.run_pass(now=now, wake=wake, judge=sup.no_judge)
        now += max(sup.WAKE_DELAYS)
    assert not sj.pending(child)
    assert woken and woken[0][0] == parent
    assert "could not be resumed after its children finished" in woken[0][1]


# ── restart ───────────────────────────────────────────────────────────────

async def test_a_pending_join_survives_the_server(env):
    _src, parent = env
    one, two = await _tree(parent)
    await cp.post_to_chat(one, "parent", "found X", "context")
    path = sup._state_path(parent)
    assert path.exists()
    saved = chat_turn_store._read(path)
    assert saved["owner"]["pid"] == os.getpid()
    assert [c["id"] for c in saved["joins"][0]["children"]] == [one, two]
    assert [c["reported"] for c in saved["joins"][0]["children"]] == [True, False]

    # The process is gone: nothing in memory.
    sj._joins.clear()
    sup._roots.clear()
    assert not sj.pending(parent)
    assert await sup.claim_orphans() == [parent]
    assert sj.pending(parent) and sj._joins[parent].children[one].reported is True
    assert sj.root_of(two) == parent

    calls, poke = _recorder()
    woken = []

    async def wake(join, notice, final):
        woken.append(notice)
    r = await sup.run_pass(now=T0, wake=wake, poke=poke, judge=sup.no_judge)
    assert r["poked"] == [two]
    await cp.post_to_chat(two, "parent", "found Y", "context")
    r = await sup.run_pass(now=T0 + 1, wake=wake, poke=poke, judge=sup.no_judge)
    assert r["woken"] == [parent] and "2 of 2 reported" in woken[0]


async def test_a_tree_owned_by_a_live_server_is_left_alone(env, monkeypatch):
    _src, parent = env
    await _tree(parent)
    sj._joins.clear()
    sup._roots.clear()
    monkeypatch.setattr(st, "_pid_alive", lambda pid: True)
    assert await sup.claim_orphans() == []
    assert not sj.pending(parent)
    monkeypatch.setattr(st, "_pid_alive", lambda pid: False)       # control
    assert await sup.claim_orphans() == [parent]


# ── depth ─────────────────────────────────────────────────────────────────

async def test_six_levels_deep_a_dead_leaf_is_restarted_and_its_report_reaches_the_root(
        env, monkeypatch):
    monkeypatch.setattr(sp, "MAX_DEPTH", 8)
    _src, root = env
    chain = [root]
    for level in range(5):
        if level == 0:
            _ask(root)
        out = await spawn(chain[-1], [{"title": f"Level {level + 1}", "instruction": "dig"}],
                          report=True, watch_join=False,
                          start_turn=starter(ERR if level == 4 else None))
        chain.append(out["children"][0]["conversationId"])
        await wait_done(chain[-1])
    leaf = chain[-1]
    assert len(chain) == 6 and all(sj.root_of(c) == root for c in chain)
    started = []

    async def wake(join, notice, final):
        started.append(("wake", join.parent_id))
        mid = sj._write_notice(join.parent_id, notice)
        await st.start_server_turn(
            join.parent_id, {"kind": "spawn_join", "final": final, "messageId": mid},
            stream_factory=factory([text("collated"), DONE], {}), resolve_model=resolve)

    async def poke(cid, cause, body, mode):
        started.append((cause, cid))
        await _real_poke()(cid, cause, body, mode)

    # The dead leaf is the only node acted on; five ancestors are waiting.
    await sup.run_pass(now=T0, wake=wake, poke=poke, judge=sup.no_judge)
    r = await sup.run_pass(now=T0 + sup.DIED_DELAYS[0], wake=wake, poke=poke,
                           judge=sup.no_judge)
    assert r["poked"] == [leaf] and started == [("died", leaf)]
    await wait_done(leaf)

    # Its report climbs one level per join.
    now = T0 + 1000
    for depth in range(5, 0, -1):
        node, above = chain[depth], chain[depth - 1]
        await cp.post_to_chat(node, "parent", f"report from level {depth}", "context")
        r = await sup.run_pass(now=now, wake=wake, poke=poke, judge=sup.no_judge)
        assert r["woken"] == [above], depth
        await wait_done(above)
        now += 1
    assert [s for s in started if s[0] == "wake"] == [("wake", c) for c in chain[4::-1]]
    assert sum(1 for s in started if s[0] != "wake") == 1
    assert "report from level 1" in json.dumps(_disk(B, root)["messages"])


# ── two passes at once ────────────────────────────────────────────────────

async def test_two_passes_at_once_start_one_turn(env):
    _src, parent = env
    await _tree(parent, ITEMS[:1])
    calls = []

    async def poke(cid, cause, body, mode):
        await asyncio.sleep(0.01)
        calls.append(cid)
    await asyncio.gather(
        sup.run_pass(now=T0, wake=_wake, poke=poke, judge=sup.no_judge),
        sup.run_pass(now=T0, wake=_wake, poke=poke, judge=sup.no_judge))
    assert len(calls) == 1


# ── the root ──────────────────────────────────────────────────────────────

async def _finished_root(parent):
    """A root whose children reported and whose resumed turn has ended."""
    ids = await _tree(parent)
    for cid in ids:
        sj.note_report(cid, parent)

    async def wake(join, notice, final):
        mid = sj._write_notice(join.parent_id, notice)
        await st.start_server_turn(
            join.parent_id, {"kind": "spawn_join", "final": final, "messageId": mid},
            stream_factory=factory([text("my answer"), DONE], {}), resolve_model=resolve)
    r = await sup.run_pass(now=T0, wake=wake, judge=sup.no_judge)
    assert r["woken"] == [parent] and r["closed"] == []
    await wait_done(parent)
    return ids


async def test_the_completion_check_resumes_a_root_missing_its_deliverable_once(env):
    _src, parent = env
    await _finished_root(parent)
    asked = []

    async def judge(root_id, failed):
        asked.append(root_id)
        return "- the comparison table"
    calls = []
    r = await sup.run_pass(now=T0 + 1, wake=_wake, poke=_real_poke(calls=calls), judge=judge)
    assert r["poked"] == [parent] and calls == [(parent, "incomplete")] and r["closed"] == []
    await wait_done(parent)
    notice = [m for m in _disk(B, parent)["messages"] if m.get(sup.NOTICE_FLAG)][-1]
    assert "completion check" in notice["content"] and "the comparison table" in notice["content"]

    # Asked once: the second time the root's turn completes, the tree closes.
    r = await sup.run_pass(now=T0 + 2, wake=_wake, poke=_real_poke(calls=calls), judge=judge)
    assert r["closed"] == [parent] and asked == [parent] and len(calls) == 1
    assert parent not in sup._roots and not sup._state_path(parent).exists()
    assert _log_actions(parent)[-1] == "closed"
    summary = _disk(B, parent)["messages"][-1]
    assert summary.get(sup.NOTICE_FLAG) and "1 turn(s) were restarted or reminded" in summary["content"]


async def test_a_complete_root_closes_quietly(env):
    _src, parent = env
    await _finished_root(parent)
    before = len(_disk(B, parent)["messages"])
    asked = []

    async def judge(root_id, failed):
        asked.append(root_id)
        return ""
    r = await sup.run_pass(now=T0 + 1, wake=_wake, judge=judge)
    assert r["closed"] == [parent] and asked == [parent]
    assert len(_disk(B, parent)["messages"]) == before        # nothing retried: no note
    assert not sup._state_path(parent).exists()


async def test_a_root_whose_resumed_turn_died_is_restarted(env):
    _src, parent = env
    ids = await _tree(parent)
    for cid in ids:
        sj.note_report(cid, parent)

    async def wake(join, notice, final):
        mid = sj._write_notice(join.parent_id, notice)
        await st.start_server_turn(
            join.parent_id, {"kind": "spawn_join", "final": final, "messageId": mid},
            stream_factory=factory(ERR, {}), resolve_model=resolve)
    await sup.run_pass(now=T0, wake=wake, judge=sup.no_judge)
    await wait_done(parent)
    calls, poke = _recorder()
    await sup.run_pass(now=T0 + 1, wake=wake, poke=poke, judge=sup.no_judge)
    r = await sup.run_pass(now=T0 + 1 + sup.DIED_DELAYS[0], wake=wake, poke=poke,
                           judge=sup.no_judge)
    assert r["poked"] == [parent] and calls[0][1] == "died"
    assert "give your answer" in calls[0][2] and 'chat_id="parent"' not in calls[0][2]


def test_the_judge_reply_is_read_strictly():
    assert sup.parse_judge("COMPLETE") == ""
    assert sup.parse_judge("MISSING:\n- the table") == "- the table"
    assert sup.parse_judge("I think it is fine") == "" and sup.parse_judge(None) == ""


# ── what fires a pass ─────────────────────────────────────────────────────

async def test_a_turn_ending_in_a_supervised_tree_requests_a_pass(env, monkeypatch):
    src, parent = env
    passes = []

    async def fake_pass(**kw):
        passes.append(kw)
        return {}
    monkeypatch.setattr(sup, "run_pass", fake_pass)
    ids = await _tree(parent)                    # watch_join=False: nothing automatic
    await asyncio.sleep(0.02)
    assert passes == []

    sup.ensure_loop()
    raw = _disk(B, ids[0])
    raw["messages"].append({"id": "h2", "role": "human", "content": "go on", "timestamp": 99})
    _write(B, ids[0], raw)
    await st.start_server_turn(ids[0], {"kind": "x"}, resolve_model=resolve,
                               stream_factory=factory([text("again"), DONE], {}))
    await wait_done(ids[0])
    await asyncio.sleep(0.02)
    assert len(passes) == 1
    # A conversation outside every tree does not.
    raw = _disk("proj-a", src)
    raw["messages"] = [{"id": "h", "role": "human", "content": "hi", "timestamp": 1}]
    _write("proj-a", src, raw)
    await st.start_server_turn(src, {"kind": "x"}, resolve_model=resolve,
                               stream_factory=factory([text("hello"), DONE], {}))
    await wait_done(src)
    await asyncio.sleep(0.02)
    assert len(passes) == 1


async def test_start_claims_and_begins_the_sweep(env, monkeypatch):
    _src, parent = env
    await _tree(parent)
    sj._joins.clear()
    sup._roots.clear()
    passes = []

    async def fake_pass(**kw):
        passes.append(1)
        return {}
    monkeypatch.setattr(sup, "run_pass", fake_pass)
    assert await sup.start() == [parent]
    await asyncio.sleep(0.02)
    assert sup._auto is True and sup._loop_task is not None and passes == [1]


def test_the_relay_and_the_server_are_wired():
    import inspect
    from pathlib import Path
    assert "spawn_supervisor.note_turn_end(turn.conversation_id)" in inspect.getsource(relay._finish)
    assert "supervisor_hung" in inspect.getsource(st.ServerTurnWriter._end_status)
    assert sup.HUNG_REASON == "supervisor_hung"
    server = (Path(__file__).resolve().parents[1] / "app" / "server.py").read_text()
    assert "spawn_supervisor" in server and ".start()" in server


# ── automatic handoff of a root ───────────────────────────────────────────

async def test_a_root_that_is_handed_off_keeps_its_tree(env):
    _src, parent = env
    one, _two = await _tree(parent)
    sj.transfer(parent, "new-root", "Target (2)")
    assert "new-root" in sup._roots and parent not in sup._roots
    assert sj.root_of(one) == "new-root" and sj._joins["new-root"].root_id == "new-root"
    assert sup._state_path("new-root").exists() and not sup._state_path(parent).exists()


# ── adopting a tree that was never supervised ─────────────────────────────

async def test_adopt_rebuilds_the_joins_from_the_records(env):
    _src, parent = env
    _ask(parent)
    out = await spawn(parent, ITEMS)                         # report=false: no join
    one, two = [c["conversationId"] for c in out["children"]]
    for cid in (one, two):
        await wait_done(cid)
    deeper = await spawn(two, [{"title": "Deeper", "instruction": "dig"}])
    grand = deeper["children"][0]["conversationId"]
    await wait_done(grand)
    await cp.post_to_chat(one, parent, "one's findings", "context")
    assert not sj.pending(parent) and sup._roots == {}

    passes = []

    async def fake_pass(**kw):
        passes.append(1)
        return {}
    real_pass = sup.run_pass
    import unittest.mock as mock
    with mock.patch.object(sup, "run_pass", fake_pass):
        res = await sup.adopt(grand)                         # from anywhere in the tree
        await asyncio.sleep(0.02)
    assert res["adopted"] is True and res["root"] == parent
    assert (res["joins"], res["children"], res["reported"]) == (2, 3, 1)
    assert passes == [1]
    assert set(sj._joins[parent].children) == {one, two}
    assert sj._joins[parent].children[one].reported is True
    assert sj._joins[parent].children[two].reported is False
    assert list(sj._joins[two].children) == [grand] and sj.root_of(grand) == parent
    assert (await sup.adopt(parent))["adopted"] is False

    # The deepest unreported node is reminded; the one waiting on it is not.
    calls, poke = _recorder()
    r = await real_pass(now=T0, wake=_wake, poke=poke, judge=sup.no_judge)
    assert r["poked"] == [grand] and [c[0] for c in calls] == [grand]


async def test_adopt_refuses_a_conversation_with_no_children(env):
    src, _parent = env
    with pytest.raises(sup.AdoptError):
        await sup.adopt(src)


# ── a node that left a job or a Task Card run going ───────────────────────
# Its turn ended on purpose.  It is not reminded, its budget is not spent,
# and it is resumed with the result when the work ends.

def _work(table):
    async def work(cid):
        return [dict(w) for w in table.get(cid, [])]
    return work


JOB = {"kind": "job", "id": "job-1", "label": "make all", "live": True, "result": "running"}


async def test_a_child_with_a_running_job_is_left_alone_and_resumed_when_it_ends(env):
    _src, parent = env
    (one,) = await _tree(parent, ITEMS[:1])
    table = {one: [JOB]}
    calls, woken = [], []

    async def wake(join, notice, final):
        woken.append(notice)

    # Far longer than the whole reminder budget takes: nothing is started.
    for dt in (0, 600, 3600, 6 * 3600):
        r = await sup.run_pass(now=T0 + dt, wake=wake, poke=_real_poke(calls=calls),
                               judge=sup.no_judge, work=_work(table))
        assert r["poked"] == r["resumed"] == r["failed"] == r["woken"] == [], dt
    child = sj._joins[parent].children[one]
    assert calls == [] and child.pokes == 0 and child.busy == ["job-1"]
    assert _log_actions(parent).count("waiting_on_work") == 1
    assert sup.status(parent)[0]["joins"][0]["children"][0]["waitingOn"] == ["job-1"]
    # Control: the same child with no work is reminded on the first pass
    # (test_an_unreported_child_is_reminded_then_failed...).

    table[one] = [{**JOB, "live": False, "result": "exited with code 2"}]
    r = await sup.run_pass(now=T0 + 7 * 3600, wake=wake, poke=_real_poke(calls=calls),
                           judge=sup.no_judge, work=_work(table))
    assert r["resumed"] == [one] and r["poked"] == [] and calls == [(one, "work_ended")]
    await wait_done(one)
    notice = [m for m in _disk(B, one)["messages"] if m.get(sup.NOTICE_FLAG)][-1]
    assert "background work you started has ended" in notice["content"]
    assert "job job-1 (make all): exited with code 2" in notice["content"]
    assert 'chat_post(chat_id="parent"' in notice["content"]
    assert child.pokes == 0 and child.resumes == 1 and child.busy == []
    assert "resumed_after_work" in _log_actions(parent)

    # From here it is an ordinary child: no report, so it is reminded.
    r = await sup.run_pass(now=T0 + 7 * 3600 + 1, wake=wake, poke=_real_poke(calls=calls),
                           judge=sup.no_judge, work=_work(table))
    assert r["poked"] == [one] and calls[-1] == (one, "unreported") and woken == []


async def test_waiting_on_work_survives_the_server(env):
    _src, parent = env
    (one,) = await _tree(parent, ITEMS[:1])
    calls, poke = _recorder()
    await sup.run_pass(now=T0, wake=_wake, poke=poke, judge=sup.no_judge,
                       work=_work({one: [JOB]}))
    sj._joins.clear()
    sup._roots.clear()
    assert await sup.claim_orphans() == [parent]
    assert sj._joins[parent].children[one].busy == ["job-1"]
    r = await sup.run_pass(now=T0 + 1, wake=_wake, poke=poke, judge=sup.no_judge,
                           work=_work({one: [{**JOB, "live": False, "result": "exited with code 0"}]}))
    assert r["resumed"] == [one] and calls[0][1] == "work_ended"


async def test_a_root_with_a_running_job_is_not_checked_or_closed(env):
    _src, parent = env
    await _finished_root(parent)
    asked = []

    async def judge(root_id, failed):
        asked.append(root_id)
        return ""
    calls, poke = _recorder()
    r = await sup.run_pass(now=T0 + 1, wake=_wake, poke=poke, judge=judge,
                           work=_work({parent: [JOB]}))
    assert r["closed"] == [] and asked == [] and parent in sup._roots
    r = await sup.run_pass(now=T0 + 2, wake=_wake, poke=poke, judge=judge,
                           work=_work({parent: [{**JOB, "live": False, "result": "exited with code 0"}]}))
    assert r["resumed"] == [parent] and calls[0][1] == "work_ended"
    assert "give your answer" in calls[0][2]


async def test_resumes_after_work_are_bounded(env):
    _src, parent = env
    (one,) = await _tree(parent, ITEMS[:1])
    child = sj._joins[parent].children[one]
    child.busy, child.resumes = ["job-1"], sup.MAX_WORK_RESUMES
    calls, poke = _recorder()
    r = await sup.run_pass(now=T0, wake=_wake, poke=poke, judge=sup.no_judge, work=_work({}))
    assert r["resumed"] == [] and calls[0][1] == "unreported"


async def test_switched_off_work_is_not_looked_at(env, monkeypatch):
    monkeypatch.setenv("ZIYA_SPAWN_SUPERVISOR", "0")
    _src, parent = env
    (one,) = await _tree(parent, ITEMS[:1])
    r = await sup.run_pass(now=T0, wake=_wake, judge=sup.no_judge, work=_work({one: [JOB]}))
    assert r["failed"] == [one] and r["woken"] == [parent]


async def test_a_real_job_and_a_real_task_run_are_seen_as_work(env, tmp_path, monkeypatch):
    """The seam: what job_start and a Task Card launch write is what the
    supervisor reads."""
    import sys
    if sys.platform.startswith("win"):
        pytest.skip("POSIX only")
    from app.models.task_run import TaskRunCreate
    from app.storage.task_bindings import TaskBindingStorage
    from app.storage.task_runs import TaskRunStorage
    from app.utils.paths import get_project_dir
    import app.jobs.manager as mgr_mod
    import app.jobs.policy as pol_mod
    _src, parent = env
    (one,) = await _tree(parent, ITEMS[:1])
    root = tmp_path / "work"
    root.mkdir()
    pj = get_project_dir(B) / "project.json"
    pj.write_text(json.dumps({**json.loads(pj.read_text()), "path": str(root)}))
    monkeypatch.setenv("ZIYA_USER_CODEBASE_DIR", str(root))
    mgr_mod._MANAGER = None
    pol_mod._POLICY = pol_mod._ShellPolicy()
    assert sup._work_sync(one) == []

    mgr = mgr_mod.get_job_manager()
    job = mgr.start("sleep 30", project_root=str(root), conversation_id=one)
    other = mgr.start("sleep 30", project_root=str(root), conversation_id="someone-else")
    try:
        items = sup._work_sync(one)
        assert [(w["kind"], w["id"], w["live"]) for w in items] == [("job", job["job_id"], True)]
        # Through the pass with the default lookup: left alone.
        calls, poke = _recorder()
        r = await sup.run_pass(now=T0, wake=_wake, poke=poke, judge=sup.no_judge)
        assert calls == [] and sj._joins[parent].children[one].busy == [job["job_id"]]
        mgr.kill(job["job_id"])
        ended = sup._work_sync(one)
        assert ended[0]["live"] is False and ended[0]["result"].startswith("exited")
        r = await sup.run_pass(now=T0 + 1, wake=_wake, poke=poke, judge=sup.no_judge)
        assert r["resumed"] == [one] and job["job_id"] in calls[0][2]
    finally:
        for j in (job, other):
            try:
                mgr.kill(j["job_id"])
            except Exception:  # noqa: BLE001
                pass

    runs = TaskRunStorage(get_project_dir(B))
    run = runs.create(TaskRunCreate(card_id="card-1", source_conversation_id=one))
    TaskBindingStorage(get_project_dir(B)).create(one, "card-1", run_id=run.id)
    live = [w for w in sup._work_sync(one) if w["kind"] == "task run"]
    assert [(w["id"], w["live"]) for w in live] == [(run.id, True)]            # queued
    runs.update_status(run.id, "awaiting_input")
    assert [w["live"] for w in sup._work_sync(one) if w["kind"] == "task run"] == [False]
    runs.update_status(run.id, "running")
    assert [w["live"] for w in sup._work_sync(one) if w["kind"] == "task run"] == [True]
    runs.update_status(run.id, "failed")
    done = [w for w in sup._work_sync(one) if w["kind"] == "task run"]
    assert done[0]["live"] is False and done[0]["result"] == "ended failed"


def test_children_are_told_how_to_wait_on_long_work():
    footer = sj.report_footer("Parent", "p1")
    assert "job_wait" in footer and "resumed then with its result" in footer


# ── one conversation taking another's place (replace) ─────────────────────

def _standin(title="Stand-in"):
    from app.models.chat import ChatCreate
    from app.storage.chats import ChatStorage
    from app.utils.paths import get_project_dir
    return ChatStorage(get_project_dir(B)).create(ChatCreate(title=title)).id


async def test_a_replacement_is_waited_on_reminded_and_its_report_counts(env):
    _src, parent = env
    one, two = await _tree(parent)
    sj.note_report(two, parent)
    child = sj._joins[parent].children[one]
    child.pokes, child.failed, child.reason = 3, True, "did not report after 3 reminder(s)"
    new = _standin()

    res = await sup.replace(one, new, caller=one)
    assert (res["replaced"], res["by"], res["reportsTo"]) == (one, new, parent)
    assert list(sj._joins[parent].children) == [new, two]
    moved = sj._joins[parent].children[new]
    assert (moved.failed, moved.pokes, moved.title) == (False, 0, "Stand-in")
    assert _disk(B, new)["spawnedBy"] == parent
    assert "replaced" in _log_actions(parent)

    # Keepalive: the replacement is the one followed; the old one is not.
    calls, poke = _recorder()
    woken = []

    async def wake(join, notice, final):
        woken.append(notice)
    await sup.run_pass(now=T0, wake=wake, poke=poke, judge=sup.no_judge)
    r = await sup.run_pass(now=T0 + sup.DIED_DELAYS[0], wake=wake, poke=poke,
                           judge=sup.no_judge)
    assert r["poked"] == [new] and [c[0] for c in calls] == [new] and woken == []

    # Notification: its report reaches the parent and completes the join.
    out = await cp.post_to_chat(new, "parent", "finished for it", "context")
    assert out["target"]["conversationId"] == parent
    assert out["join"] == {"reported": 2, "total": 2}
    r = await sup.run_pass(now=T0 + 100, wake=wake, poke=poke, judge=sup.no_judge)
    assert r["woken"] == [parent] and "Stand-in" in woken[0] and "2 of 2 reported" in woken[0]


async def test_the_replaced_conversations_children_report_to_the_replacement(env):
    _src, parent = env
    one, _two = await _tree(parent)
    out = await spawn(one, [{"title": "Deeper", "instruction": "dig"}],
                      report=True, watch_join=False)
    grand = out["children"][0]["conversationId"]
    await wait_done(grand)
    new = _standin()
    res = await sup.replace(one, new)
    assert res["waitingOn"] == [grand] and not sj.pending(one) and sj.pending(new)
    assert cp._spawner_of(grand) == new
    posted = await cp.post_to_chat(grand, "parent", "deep finding", "context")
    assert posted["target"]["conversationId"] == new and posted["join"]["reported"] == 1

    # After a restart the same holds.
    sj._joins.clear()
    sj._aliases.clear()
    sup._roots.clear()
    assert cp._spawner_of(grand) == one                       # control: nothing in memory
    assert await sup.claim_orphans() == [parent]
    assert cp._spawner_of(grand) == new and sj.root_of(new) == parent


async def test_a_conversation_can_be_replaced_by_one_of_its_own_children(env):
    _src, parent = env
    one, two = await _tree(parent)
    out = await spawn(one, [{"title": "A", "instruction": "a"}, {"title": "B", "instruction": "b"}],
                      report=True, watch_join=False)
    a, b = [c["conversationId"] for c in out["children"]]
    for cid in (a, b):
        await wait_done(cid)
    await sup.replace(one, a, caller=a)
    assert list(sj._joins[parent].children) == [a, two]
    assert list(sj._joins[a].children) == [b] and not sj.pending(one)
    assert _disk(B, a)["spawnedBy"] == parent


async def test_the_root_can_be_replaced(env):
    _src, parent = env
    one, _two = await _tree(parent)
    new = _standin("New top")
    res = await sup.replace(parent, new, caller=one)          # asked from inside the tree
    assert res["root"] == new and res["reportsTo"] is None
    assert new in sup._roots and parent not in sup._roots and sj.root_of(one) == new
    assert "spawnedBy" not in _disk(B, new)
    assert sup._state_path(new).exists() and not sup._state_path(parent).exists()
    assert cp._spawner_of(one) == new


async def test_replace_refusals_change_nothing(env):
    src, parent = env
    one, two = await _tree(parent)
    new = _standin()
    before = (list(sj._joins[parent].children), _disk(B, new))
    for args, kw, needle in (
        ((new, one), {}, "not waited on"),                    # the stand-in has no place
        ((one, two), {}, "already has a place"),
        ((one, one), {}, "different conversation"),
        ((one, new), {"caller": src}, "Only a conversation in that tree"),
        ((one, "no-such-id"), {}, "No conversation found"),
        ((one, src), {}, "same project"),
    ):
        with pytest.raises(sup.ReplaceError) as e:
            await sup.replace(*args, **kw)
        assert needle in str(e.value), needle
    sj.note_report(one, parent)
    with pytest.raises(sup.ReplaceError) as e:
        await sup.replace(one, new)
    assert "already reported" in str(e.value)
    assert (list(sj._joins[parent].children), _disk(B, new)) == before


# ── a handoff is followed ─────────────────────────────────────────────────

def _hand_off(old, new):
    raw = _disk(B, old)
    raw["handedOffTo"] = new                 # what a handoff commit writes on the source
    _write(B, old, raw)


async def test_a_handed_off_child_is_followed_to_its_continuation(env):
    _src, parent = env
    one, two = await _tree(parent)
    new = _standin("Direction one (2)")
    calls, poke = _recorder()
    r = await sup.run_pass(now=T0, wake=_wake, poke=poke, judge=sup.no_judge)
    assert r["followed"] == [] and one in [c[0] for c in calls]       # control: not handed off

    _hand_off(one, new)
    r = await sup.run_pass(now=T0 + 1, wake=_wake, poke=poke, judge=sup.no_judge)
    assert r["followed"] == [new]
    assert list(sj._joins[parent].children) == [new, two]
    assert _disk(B, new)["spawnedBy"] == parent
    note = next(m for m in _disk(B, new)["messages"] if m.get(sup.NOTICE_FLAG))
    assert "taken over a place" in note["content"] and 'chat_id="parent"' in note["content"]
    assert "followed_handoff" in _log_actions(parent)
    out = await cp.post_to_chat(new, "parent", "done", "context")
    assert out["target"]["conversationId"] == parent and out["join"]["reported"] == 1
    # Followed once.
    r = await sup.run_pass(now=T0 + 2, wake=_wake, poke=poke, judge=sup.no_judge)
    assert r["followed"] == []


async def test_a_handed_off_parent_takes_its_tree_and_its_childrens_reports_with_it(env):
    _src, parent = env
    one, _two = await _tree(parent)
    new = _standin("Target (2)")
    _hand_off(parent, new)
    calls, poke = _recorder()
    r = await sup.run_pass(now=T0, wake=_wake, poke=poke, judge=sup.no_judge)
    assert r["followed"] == [new] and new in sup._roots and parent not in sup._roots
    assert sj.pending(new) and not sj.pending(parent)
    out = await cp.post_to_chat(one, "parent", "one's findings", "context")
    assert out["target"]["conversationId"] == new
    note = next(m for m in _disk(B, new)["messages"] if m.get(sup.NOTICE_FLAG))
    assert "2 child conversation(s) now report here" in note["content"]


async def test_a_handoff_that_cannot_be_followed_is_logged_once(env):
    _src, parent = env
    one, two = await _tree(parent)
    _hand_off(one, two)                      # two already has its own place
    calls, poke = _recorder()
    for dt in (0, 1):
        r = await sup.run_pass(now=T0 + dt, wake=_wake, poke=poke, judge=sup.no_judge)
        assert r["followed"] == []
    assert list(sj._joins[parent].children) == [one, two]
    assert _log_actions(parent).count("handoff_not_followed") == 1
