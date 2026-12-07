"""The running-turn cap queues, it does not refuse (app/utils/chat_spawn.py).

A chat_spawn call that would pass the lineage's cap used to raise and
create nothing, which ended the branch that made it.  Every child is now
created; those over the cap wait and are started as running turns end.

Real records under a temp ZIYA_HOME, the real relay and the real server
turn; only the model stream is replaced.
"""
import asyncio

import pytest

import app.agents.chat_turn_relay as relay
from app.utils import chat_spawn as sp
from app.utils import spawn_join as sj
from app.utils import spawn_supervisor as sup

from tests.test_chat_spawn import ITEMS, _ask, _chat_files, spawn, starter  # noqa: F401
from tests.test_server_turn import (  # noqa: F401 -- env is a fixture
    B, DONE, _disk, env, sse, text, wait_done, wait_for,
)

T0 = 1_000_000.0
ERR = [text("partial"), sse({"error": "boom"}), DONE]


@pytest.fixture(autouse=True)
def _clean(monkeypatch):
    monkeypatch.delenv("ZIYA_SPAWN_SUPERVISOR", raising=False)
    monkeypatch.delenv("ZIYA_SPAWN_MAX_RUNNING", raising=False)
    sp._reset_for_tests()
    yield
    sp._reset_for_tests()


def _complete(cid):
    return _disk(B, cid)["messages"][-1].get("turnStatus") == "complete"


def _state(parent, cid):
    return sj.child_state(cid, sj._joins[parent].children[cid],
                          set(relay.active_conversation_ids()))


async def _wake(join, notice, final):
    pass


async def test_children_over_the_cap_are_created_queued_and_start_as_turns_end(env, monkeypatch):
    monkeypatch.setenv("ZIYA_SPAWN_MAX_RUNNING", "2")
    _src, parent = env
    gate = asyncio.Event()
    inner = starter([text("a"), text("b"), DONE], gate=gate, gate_after=1)
    seen = []

    def start(cid, trigger):
        seen.append(sp.running_for_root(parent))      # includes this child
        return inner(cid, trigger)

    before = _chat_files()
    items = [{"title": f"Avenue {n}", "instruction": f"Pursue avenue {n}."} for n in range(5)]
    out = await spawn(parent, items, start_turn=start)

    kids = out["children"]
    ids = [c["conversationId"] for c in kids]
    assert out["success"] and len(_chat_files()) == len(before) + 5      # nothing refused
    assert [bool(c.get("queued")) for c in kids] == [False, False, True, True, True]
    assert all(c.get("turnId") for c in kids[:2]) and not any(c.get("turnId") for c in kids[2:])
    assert "3 more were created and are queued" in out["message"]
    assert sp.running_for_root(parent) == 2 and sp.queued_count() == 3
    assert set(ids[:2]) <= set(relay.active_conversation_ids())
    assert not set(ids[2:]) & set(relay.active_conversation_ids())

    gate.set()                           # nothing else is called from here on
    for cid in ids:
        await wait_for(lambda cid=cid: _complete(cid))
    assert sp.queued_count() == 0
    assert len(seen) == 5 and max(seen) <= 2          # the cap held throughout
    # Started in the order they were asked for.
    for cid, item in zip(ids, items):
        assert _disk(B, cid)["title"] == item["title"]
        assert _disk(B, cid)["messages"][-1]["content"] == "ab"


async def test_under_the_cap_nothing_is_queued(env):
    _src, parent = env
    out = await spawn(parent, ITEMS)
    assert not any(c.get("queued") for c in out["children"])
    assert "queued" not in out["message"] and sp.queued_count() == 0


async def test_a_second_call_does_not_jump_the_queue(env, monkeypatch):
    monkeypatch.setenv("ZIYA_SPAWN_MAX_RUNNING", "1")
    _src, parent = env
    gate = asyncio.Event()
    order = []
    inner = starter([text("a"), text("b"), DONE], gate=gate, gate_after=1)

    def start(cid, trigger):
        order.append(cid)
        return inner(cid, trigger)

    first = await spawn(parent, ITEMS, start_turn=start)
    second = await spawn(parent, ITEMS[:1], start_turn=start)
    a, b = (c["conversationId"] for c in first["children"])
    c = second["children"][0]["conversationId"]
    assert second["children"][0].get("queued") and order == [a]
    gate.set()
    for cid in (a, b, c):
        await wait_for(lambda cid=cid: _complete(cid))
    assert order == [a, b, c]


async def test_a_queued_child_holds_the_join_and_is_not_restarted_or_reminded(env, monkeypatch):
    monkeypatch.setenv("ZIYA_SPAWN_MAX_RUNNING", "1")
    _src, parent = env
    _ask(parent)
    gate = asyncio.Event()
    out = await spawn(parent, ITEMS, report=True, watch_join=False,
                      start_turn=starter([text("a"), text("b"), DONE], gate=gate, gate_after=1))
    one, two = (c["conversationId"] for c in out["children"])
    assert _state(parent, one) == "running" and _state(parent, two) == "queued"
    assert sj.describe(parent)[1]["state"] == sj._STATE_TEXT["queued"]

    calls = []

    async def poke(cid, cause, body, mode):
        calls.append((cid, cause))

    # Long past every restart and reminder delay.
    r = await sup.run_pass(now=T0 + 100_000, wake=_wake, poke=poke, judge=sup.no_judge)
    assert calls == [] and r["poked"] == [] and r["failed"] == [] and r["woken"] == []
    assert sj.pending(parent) and _state(parent, two) == "queued"

    gate.set()
    await wait_for(lambda: _complete(two))
    child = sj._joins[parent].children[two]
    assert child.started and not child.queued and _state(parent, two) != "queued"


async def test_a_queued_child_whose_start_raises_is_left_to_the_supervisor(env, monkeypatch):
    monkeypatch.setenv("ZIYA_SPAWN_MAX_RUNNING", "1")
    _src, parent = env
    _ask(parent)
    gate = asyncio.Event()
    inner = starter([text("a"), text("b"), DONE], gate=gate, gate_after=1)
    calls = []

    def start(cid, trigger):
        calls.append(cid)
        if len(calls) > 1:
            raise RuntimeError("no model")
        return inner(cid, trigger)

    out = await spawn(parent, ITEMS, report=True, watch_join=False, start_turn=start)
    one, two = (c["conversationId"] for c in out["children"])
    gate.set()
    await wait_for(lambda: _complete(one))
    await wait_for(lambda: len(calls) == 2)
    await wait_for(lambda: not sj._joins[parent].children[two].queued)
    child = sj._joins[parent].children[two]
    assert not child.started and "no model" in child.error
    assert _state(parent, two) == "silent" and sp.queued_count() == 0


async def test_a_restart_waits_for_a_slot_and_spends_no_attempt(env, monkeypatch):
    monkeypatch.setenv("ZIYA_SPAWN_MAX_RUNNING", "1")
    _src, parent = env
    _ask(parent)
    out = await spawn(parent, ITEMS[:1], report=True, watch_join=False, start_turn=starter(ERR))
    one = out["children"][0]["conversationId"]
    await wait_done(one)
    await wait_for(lambda: _disk(B, one)["messages"][-1].get("turnStatus") == "error")

    calls = []

    async def poke(cid, cause, body, mode):
        calls.append((cid, cause))

    # Another turn of this lineage holds the only slot.
    sp._track("other", parent)
    busy = lambda: ["other"]                                   # noqa: E731
    kw = dict(wake=_wake, poke=poke, judge=sup.no_judge)
    await sup.run_pass(now=T0, active_ids=busy, **kw)
    r = await sup.run_pass(now=T0 + sup.DIED_DELAYS[0] + 1, active_ids=busy, **kw)
    child = sj._joins[parent].children[one]
    assert calls == [] and r["poked"] == [] and child.pokes == 0 and not child.failed

    r = await sup.run_pass(now=T0 + sup.DIED_DELAYS[0] + 2, active_ids=lambda: [], **kw)
    assert r["poked"] == [one] and calls == [(one, "died")] and child.pokes == 1


async def test_a_turn_started_later_in_a_child_still_counts_against_the_cap(env):
    _src, parent = env
    out = await spawn(parent, ITEMS[:1])
    one = out["children"][0]["conversationId"]
    await wait_done(one)
    assert sp.running_for_root(parent) == 0
    # A restart or a wake: the same conversation, running again.
    assert sp.running_for_root(parent, [one]) == 1
    assert sp.has_slot(parent, [one])                       # a root is never gated
    sp._root_cap[parent] = 1
    assert not sp.has_slot(one, [one])


def test_the_cap_setting(monkeypatch):
    assert (sp.running_cap(False), sp.running_cap(True)) == (sp.MAX_RUNNING, sp.EXHAUSTIVE_MAX_RUNNING)
    monkeypatch.setenv("ZIYA_SPAWN_MAX_RUNNING", "200")
    assert sp.running_cap(False) == sp.running_cap(True) == 200
    for bad in ("0", "-3", "many"):
        monkeypatch.setenv("ZIYA_SPAWN_MAX_RUNNING", bad)
        assert sp.running_cap(True) == sp.EXHAUSTIVE_MAX_RUNNING


# ── priority under contention ─────────────────────────────────────────────

def _ordered_starter(order):
    gate = asyncio.Event()
    inner = starter([text("a"), text("b"), DONE], gate=gate, gate_after=1)

    def start(cid, trigger):
        order.append(cid)
        return inner(cid, trigger)
    return gate, start


async def test_under_contention_the_higher_priority_child_starts_first(env, monkeypatch):
    monkeypatch.setenv("ZIYA_SPAWN_MAX_RUNNING", "1")
    _src, parent = env
    order = []
    gate, start = _ordered_starter(order)
    items = [{"title": "Normal", "instruction": "Pursue n."},
             {"title": "Low", "instruction": "Pursue l.", "priority": "low"},
             {"title": "High", "instruction": "Pursue h.", "priority": "high"}]
    out = await spawn(parent, items, start_turn=start)
    kids = out["children"]
    n, lo, hi = (c["conversationId"] for c in kids)
    # The result keeps the order asked for; the high one took the only slot.
    assert [c["title"] for c in kids] == ["Normal", "Low", "High"]
    assert [bool(c.get("queued")) for c in kids] == [True, True, False]
    assert [c.get("priority") for c in kids] == [None, "low", "high"]
    assert order == [hi]
    assert "highest priority first" in out["message"]
    gate.set()
    for cid in (n, lo, hi):
        await wait_for(lambda cid=cid: _complete(cid))
    assert order == [hi, n, lo]


async def test_a_later_high_priority_child_starts_before_earlier_queued_ones(env, monkeypatch):
    monkeypatch.setenv("ZIYA_SPAWN_MAX_RUNNING", "1")
    _src, parent = env
    order = []
    gate, start = _ordered_starter(order)
    first = await spawn(parent, ITEMS, start_turn=start)
    a, b = (c["conversationId"] for c in first["children"])
    second = await spawn(parent, [{"title": "Urgent", "instruction": "Pursue u.",
                                   "priority": "high"}], start_turn=start)
    c = second["children"][0]["conversationId"]
    # No preemption: the running child keeps its slot.
    assert second["children"][0].get("queued") and order == [a]
    gate.set()
    for cid in (a, b, c):
        await wait_for(lambda cid=cid: _complete(cid))
    assert order == [a, c, b]


async def test_an_unknown_priority_is_refused_and_nothing_is_created(env):
    _src, parent = env
    assert sp._clean_items(ITEMS[:1])[0]["priority"] == "normal"
    before = _chat_files()
    with pytest.raises(sp.ChatSpawnError, match="priority must be one of high, normal, low"):
        await spawn(parent, [{**ITEMS[0], "priority": "urgent"}])
    assert _chat_files() == before


def test_the_tool_passes_priority_through():
    from app.mcp.tools.chat_spawn_tool import ChatSpawnInput
    parsed = ChatSpawnInput(items=[{"title": "t", "instruction": "i", "priority": "high"},
                                   {"title": "u", "instruction": "j"}])
    clean = sp._clean_items([i.model_dump() for i in parsed.items])
    assert [it["priority"] for it in clean] == ["high", "normal"]
