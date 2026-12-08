"""A server stop holds the server-started turns that were running
(app/agents/chat_turn_relay.py ``halt_for_shutdown``,
app/utils/spawn_supervisor.py ``note_shutdown``).

Reported 2026-12-05: stopping the server let every turn in flight go.  A
node of a ``chat_spawn(report=true)`` tree was restarted a minute after the
next start at the cost of one of its three restarts; a server-started turn
in no tree was only marked interrupted; and a stop made with a second
Ctrl-C recorded each of them as stopped by a person, which is never
restarted.

Now the turns running at the stop are handed to the spawn supervisor with
their state written, and the next start resumes each at once from its
record, with nothing counted.

Real records under a temp ZIYA_HOME, the real relay, the real server turn
and the real supervisor pass; only the model stream is replaced.
"""
import asyncio

import pytest

import app.agents.chat_turn_relay as relay
from app.agents import chat_turn_store
from app.utils import chat_spawn as sp
from app.utils import server_turn as st
from app.utils import spawn_join as sj
from app.utils import spawn_supervisor as sup

from tests.test_chat_spawn import ITEMS, _ask, spawn, starter  # noqa: F401
from tests.test_server_turn import (  # noqa: F401 -- env is a fixture
    B, DONE, _answer, _disk, _write, env, factory, resolve, submit, text, wait_done, wait_for,
)

T0 = 1_000_000.0


@pytest.fixture(autouse=True)
def _clean(monkeypatch):
    monkeypatch.delenv("ZIYA_SPAWN_SUPERVISOR", raising=False)
    sp._reset_for_tests()
    yield
    sp._reset_for_tests()


async def _running(src, dst):
    """A server-started turn in ``dst`` that has said "half an answer" and
    is waiting on its model.  Returns its relay turn id."""
    gate = asyncio.Event()
    out = await submit(src, dst, [text("half an answer"), text(" never sent"), DONE], {},
                       gate=gate, gate_after=1)
    await wait_for(lambda: [m for m in _answer(dst) if m["turnStatus"] == "streaming"])
    return out["turnId"]


def _restart(monkeypatch):
    """What the next server process starts with: nothing in memory."""
    sj._joins.clear()
    sj._aliases.clear()
    sup._roots.clear()
    relay._reset_for_tests()
    monkeypatch.setattr(relay, "_BOOT_ID", "a-later-boot")


def _poke(seen, calls):
    """The default poke with the model stream replaced."""
    async def poke(cid, cause, body, mode):
        calls.append((cid, cause))
        mid = sj._write_notice(cid, body, title=sup.NOTICE_TITLE, flag=sup.NOTICE_FLAG)
        await st.start_server_turn(
            cid, {"kind": "supervisor", "cause": cause, "messageId": mid},
            stream_factory=factory([text("carried on"), DONE], seen),
            resolve_model=resolve, research_mode=mode)
    return poke


def _recorder():
    calls = []

    async def poke(cid, cause, body, mode):
        calls.append((cid, cause, body))
    return calls, poke


async def _wake(join, notice, final):
    pass


async def _no_check(root_id, failed):
    raise AssertionError("the completion check ran for a conversation in no tree")


def _notices(cid):
    return [m for m in _disk(B, cid)["messages"] if m.get(sup.NOTICE_FLAG)]


# ── a turn in no tree ─────────────────────────────────────────────────────

async def test_a_lone_server_turn_running_at_a_stop_is_resumed_at_once_after_the_restart(
        env, monkeypatch):
    src, dst = env
    turn_id = await _running(src, dst)
    await asyncio.wait_for(relay.shutdown_all(), 5)

    # It ended with its last state on the record, and is held for the restart.
    (cut,) = _answer(dst)
    assert cut["turnStatus"] == "interrupted" and cut["content"] == "half an answer"
    assert sup._roots[dst].lone is True and sup._roots[dst].halted == turn_id
    assert sup._state_path(dst).exists()

    _restart(monkeypatch)
    assert await sup.claim_orphans() == [dst]
    assert sup._roots[dst].lone is True and sup._roots[dst].halted == turn_id
    seen, calls = {}, []
    r = await sup.run_pass(now=T0, wake=_wake, poke=_poke(seen, calls), judge=_no_check)
    assert r["poked"] == [dst] and calls == [(dst, "shutdown")]      # no delay
    await wait_done(dst)

    # The resumed turn was given what the stopped one had said.
    body = seen["body"]
    assert {"type": "ai", "content": "half an answer"}.items() <= body["chat_history"][-1].items()
    assert "the server was stopped while your last turn was running" in body["question"]
    (notice,) = _notices(dst)
    assert "finish the answer you were giving" in notice["content"]
    assert "Restart" not in notice["content"] and "chat_post" not in notice["content"]
    last = _disk(B, dst)["messages"][-1]
    assert last["turnStatus"] == "complete" and last["content"] == "carried on"
    assert last["serverTurn"]["cause"] == "shutdown"

    # Nothing was counted, and the conversation is let go once it finishes.
    root = sup._roots[dst]
    assert (root.pokes, root.retried, root.halted) == (0, 0, "")
    r = await sup.run_pass(now=T0 + 1, wake=_wake, poke=_poke(seen, calls), judge=_no_check)
    assert r["closed"] == [dst] and dst not in sup._roots
    assert not sup._state_path(dst).exists()
    assert len(_notices(dst)) == 1 and len(calls) == 1           # no closing note


async def test_control_a_turn_a_person_stopped_is_not_held(env):
    src, dst = env
    await _running(src, dst)
    await relay.cancel_turn(dst)
    await wait_done(dst)
    await asyncio.wait_for(relay.shutdown_all(), 5)
    assert _answer(dst)[0]["turnStatus"] == "stopped"
    assert dst not in sup._roots and not sup._state_path(dst).exists()


# ── a node of a tree ──────────────────────────────────────────────────────

async def test_a_tree_child_running_at_a_stop_is_resumed_without_spending_a_restart(
        env, monkeypatch):
    _src, parent = env
    _ask(parent)
    gate = asyncio.Event()
    out = await spawn(parent, ITEMS, report=True, watch_join=False,
                      start_turn=starter([text("found half"), text("x"), DONE],
                                         gate=gate, gate_after=1))
    one, two = [c["conversationId"] for c in out["children"]]
    for cid in (one, two):
        await wait_for(lambda cid=cid: [m for m in _disk(B, cid)["messages"]
                                        if m.get("turnStatus") == "streaming"])
    # Control: ``two`` was cut off before the stop, for another reason.
    await relay.cancel_turn(two, sup.HUNG_REASON)
    await wait_done(two)
    turn_one = relay.status(one)["turn_id"]
    await asyncio.wait_for(relay.shutdown_all(), 5)
    for cid in (one, two):
        assert _disk(B, cid)["messages"][-1]["turnStatus"] == "interrupted"
    children = sj._joins[parent].children
    assert children[one].halted == turn_one and children[two].halted == ""
    assert not sup._roots[parent].lone

    _restart(monkeypatch)
    assert await sup.claim_orphans() == [parent]
    children = sj._joins[parent].children
    assert children[one].halted == turn_one and children[two].halted == ""

    calls, poke = _recorder()
    r = await sup.run_pass(now=T0, wake=_wake, poke=poke, judge=sup.no_judge)
    assert r["poked"] == [one]                                   # at once; ``two`` waits
    (cid, cause, body), = calls
    assert (cid, cause) == (one, "shutdown")
    assert "the server was stopped" in body and 'chat_post(chat_id="parent"' in body
    assert (children[one].pokes, children[one].halted) == (0, "")
    assert sup._roots[parent].retried == 0

    r = await sup.run_pass(now=T0 + sup.DIED_DELAYS[0], wake=_wake, poke=poke,
                           judge=sup.no_judge)
    assert r["poked"] == [two] and calls[-1][1] == "died"
    assert "Restart 1 of 3" in calls[-1][2]
    assert children[two].pokes == 1 and sup._roots[parent].retried == 1


# ── a stop that skips the lifespan shutdown (a second Ctrl-C) ─────────────

async def test_a_forced_stop_records_the_turn_as_interrupted_and_holds_it(env):
    src, dst = env
    turn_id = await _running(src, dst)
    assert relay.halt_for_shutdown() == [dst]       # app.main, when serve() returns
    relay._turns[dst].task.cancel()                 # asyncio.run, to the tasks left
    await wait_done(dst)
    assert _answer(dst)[0]["turnStatus"] == "interrupted"
    assert relay.status(dst)["end_reason"] == "server_shutdown"
    assert sup._roots[dst].halted == turn_id and sup._state_path(dst).exists()


async def test_control_without_the_hook_the_same_cancel_reads_as_a_persons_stop(env):
    src, dst = env
    await _running(src, dst)
    relay._turns[dst].task.cancel()
    await wait_done(dst)
    assert _answer(dst)[0]["turnStatus"] == "stopped"
    # ... which the supervisor never restarts.
    assert sup.classify({"status": "stopped", "error": ""})[0] in sup._TERMINAL
    assert not sup._roots


async def test_browser_turns_and_turns_waiting_for_apply_are_not_handed_over(env):
    src, dst = env
    gate = asyncio.Event()

    async def typed():
        yield text("a browser's turn")
        await gate.wait()

    await relay.start_turn("typed-1", typed())
    await _running(src, dst)
    relay._turns[dst].awaiting_apply = True
    assert relay.halt_for_shutdown() == []
    assert not sup._roots
    # Both are still marked as ended by the stop, not by a person.
    assert relay._turns["typed-1"].end_reason == "server_shutdown"
    assert relay._turns[dst].end_reason == "server_shutdown"
    relay._turns[dst].awaiting_apply = False        # control: the same call, repeated
    assert relay.halt_for_shutdown() == [dst]
    assert list(sup._roots) == [dst]
    await asyncio.wait_for(relay.shutdown_all(), 5)


# ── the mark is spent once ────────────────────────────────────────────────

async def test_a_resume_that_cannot_be_made_is_an_ordinary_restart_from_then_on(
        env, monkeypatch):
    src, dst = env
    await _running(src, dst)
    await asyncio.wait_for(relay.shutdown_all(), 5)
    _restart(monkeypatch)
    assert await sup.claim_orphans() == [dst]
    attempts = []

    async def failing(cid, cause, body, mode):
        attempts.append(cause)
        raise RuntimeError("no model can stream")

    r = await sup.run_pass(now=T0, wake=_wake, poke=failing, judge=_no_check)
    root = sup._roots[dst]
    assert r["poked"] == [] and attempts == ["shutdown"]
    assert (root.halted, root.pokes) == ("", 0)
    calls, poke = _recorder()
    r = await sup.run_pass(now=T0 + 1, wake=_wake, poke=poke, judge=_no_check)
    assert r["poked"] == [dst] and calls[0][1] == "died"
    assert "Restart 1 of 3" in calls[0][2]
    assert (root.pokes, root.retried) == (1, 1)


async def test_a_later_turn_that_was_cut_off_is_not_read_as_the_stop(env, monkeypatch):
    src, dst = env
    await _running(src, dst)
    await asyncio.wait_for(relay.shutdown_all(), 5)
    _restart(monkeypatch)
    assert await sup.claim_orphans() == [dst]
    # Someone asked again, and that turn went quiet and was cancelled.
    raw = _disk(B, dst)
    raw["messages"].append({"id": "h-again", "role": "human", "content": "again", "timestamp": 50})
    _write(B, dst, raw)
    gate = asyncio.Event()
    await st.start_server_turn(
        dst, {"kind": "peer_post"}, resolve_model=resolve,
        stream_factory=factory([text("second try"), text("x"), DONE], {}, gate=gate, gate_after=1))
    await wait_for(lambda: _disk(B, dst)["messages"][-1].get("turnStatus") == "streaming")
    await relay.cancel_turn(dst, sup.HUNG_REASON)
    await wait_done(dst)
    assert _disk(B, dst)["messages"][-1]["turnStatus"] == "interrupted"

    calls, poke = _recorder()
    r = await sup.run_pass(now=T0, wake=_wake, poke=poke, judge=_no_check)
    assert r["poked"] == [] and calls == []         # an ordinary death waits its delay
    assert sup._roots[dst].halted == ""
    r = await sup.run_pass(now=T0 + sup.DIED_DELAYS[0], wake=_wake, poke=poke, judge=_no_check)
    assert r["poked"] == [dst] and calls[0][1] == "died"


async def test_a_held_conversation_that_spawns_reporting_children_becomes_an_ordinary_tree(env):
    _src, dst = env
    assert sup.note_shutdown([(dst, "t1")]) == [dst]
    root = sup._roots[dst]
    assert (root.lone, root.checked, root.resumed) == (True, True, True)
    sj.register(dst, [{"conversationId": "kid", "title": "Kid"}], watch=False)
    assert sup._roots[dst] is root
    assert (root.lone, root.checked, root.resumed) == (False, False, False)


async def test_nothing_is_held_with_the_supervisor_switched_off(env, monkeypatch):
    src, dst = env
    monkeypatch.setenv("ZIYA_SPAWN_SUPERVISOR", "0")
    await _running(src, dst)
    await asyncio.wait_for(relay.shutdown_all(), 5)
    assert _answer(dst)[0]["turnStatus"] == "interrupted"
    assert not sup._roots and not sup._state_path(dst).exists()


# ── a turn that never unwound: what the exit deadline saves ───────────────

async def test_the_deadline_flush_saves_what_an_unfinished_turn_produced(env):
    src, dst = env
    gate = asyncio.Event()
    await submit(src, dst, [text("first part"), text(", second part"), text("never"), DONE],
                 {}, gate=gate, gate_after=2)
    await wait_for(lambda: "second part" in "".join(relay._turns[dst].frames))
    await wait_for(lambda: _answer(dst))
    # Control: the saves on disk are behind what the turn has produced.
    assert _answer(dst)[0]["content"] == "first part"
    assert chat_turn_store.load_status(dst) is None

    relay_saved, record_saved = await asyncio.to_thread(     # from another thread
        lambda: (relay.flush_unfinished_sync(), st.flush_writers_sync()))
    assert relay_saved == [dst] and record_saved == [dst]
    rec = chat_turn_store.load_status(dst)
    assert rec["active"] is True                    # the next start reads it as cut off
    frames = chat_turn_store.load_frames(dst, rec["turn_id"])["frames"]
    assert "first part, second part" in "".join(frames)
    (saved,) = _answer(dst)
    assert saved["content"] == "first part, second part" and saved["turnStatus"] == "streaming"

    await asyncio.wait_for(relay.shutdown_all(), 5)
    # A finished turn is not written again.
    assert relay.flush_unfinished_sync() == [] and st.flush_writers_sync() == []
