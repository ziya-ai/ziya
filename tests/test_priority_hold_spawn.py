"""The priority hold across a real chat_spawn by the conversation that has it.

Reported 2026-12-23: when the conversation designated as priority spawned
children of its own, everything else that was held went on again.

Real records under a temp ZIYA_HOME, the real relay, the real server turn,
the real join and supervisor registration; only the model stream is
replaced.  Asserted on the gate itself: a turn of another conversation that
is waiting at ``priority_hold.wait`` is still waiting after the spawn, and
after the children have finished.
"""
import asyncio

import pytest

import app.agents.chat_turn_relay as relay
from app.utils import chat_spawn as sp
from app.utils import priority_hold as ph

from tests.test_chat_spawn import spawn, starter  # noqa: F401
from tests.test_server_turn import (  # noqa: F401 -- env is a fixture
    B, DONE, _disk, env, text, wait_for,
)

OTHER, THIRD = "conv-other", "conv-third"


@pytest.fixture(autouse=True)
def _clean(monkeypatch):
    monkeypatch.delenv("ZIYA_SPAWN_SUPERVISOR", raising=False)
    monkeypatch.setenv("ZIYA_SPAWN_MAX_RUNNING", "2")
    monkeypatch.setattr(ph, "POLL_SECONDS", 0.01)
    ph._reset_for_tests()
    sp._reset_for_tests()
    yield
    ph._reset_for_tests()
    sp._reset_for_tests()


async def _waiter(cid):
    return [ev async for ev in ph.wait(cid)]


def _complete(cid):
    return _disk(B, cid)["messages"][-1].get("turnStatus") == "complete"


@pytest.mark.parametrize("report", [False, True])
async def test_a_spawn_by_the_owner_leaves_everything_else_held(env, report):
    _src, parent = env
    ph.claim(parent)
    held = asyncio.ensure_future(_waiter(OTHER))
    await wait_for(lambda: ph.is_waiting(OTHER))

    gate = asyncio.Event()
    items = [{"title": f"Avenue {n}", "instruction": f"Pursue avenue {n}."} for n in range(4)]
    # watch_join=False: the join is registered, the supervisor's own loop
    # (which would restart "unreported" children on a real model) is not.
    out = await spawn(parent, items, report=report, watch_join=False,
                      start_turn=starter([text("a"), DONE], gate=gate, gate_after=1))
    ids = [c["conversationId"] for c in out["children"]]
    assert out["success"] and sum(bool(c.get("queued")) for c in out["children"]) == 2

    # The owner's children are its work; nothing else was let go.
    assert all(not ph.should_wait(cid, launcher=None) for cid in ids)
    assert ph.status()["owner"] == parent
    assert ph.should_wait(THIRD, launcher=None)
    await asyncio.sleep(0.1)
    assert not held.done() and ph.is_waiting(OTHER)

    gate.set()
    for cid in ids:                       # queued ones start as the others end
        await wait_for(lambda cid=cid: _complete(cid))
    await asyncio.sleep(0.1)
    assert ph.status()["owner"] == parent
    assert not held.done() and ph.is_waiting(OTHER)
    assert ph.should_wait(THIRD, launcher=None)

    ph.release()
    events = await asyncio.wait_for(held, 2.0)
    assert events[-1]["state"] == "awaiting_model_response"


# ── the owner is itself a spawned child ───────────────────────────────────
# Its siblings are held at the gate, and a held turn is still a running
# turn.  When they filled the lineage's running cap, the owner's own
# children were queued behind them and never started; with nothing of the
# owner's running, the hold then lapsed as "idle" and everything went on.

async def _owner_among_held_siblings(env):
    """A lineage at its cap of 2 with both running turns held at the gate.
    Returns (owner, siblings, sibling gate, sibling waiters)."""
    _src, root = env
    gate = asyncio.Event()
    quick, slow = starter([text("done"), DONE]), starter([text("a"), DONE], gate=gate, gate_after=1)
    n = [0]

    def start(cid, trigger):               # the first child ends at once: the owner
        n[0] += 1
        return (quick if n[0] == 1 else slow)(cid, trigger)

    items = [{"title": f"Branch {i}", "instruction": f"Do {i}."} for i in range(3)]
    out = await spawn(root, items, start_turn=start)
    owner, *siblings = [c["conversationId"] for c in out["children"]]
    await wait_for(lambda: _complete(owner))
    await wait_for(lambda: set(siblings) <= set(relay.active_conversation_ids()))
    assert sp.running_for_root(root) == 2 and sp.queued_count() == 0
    ph.claim(owner)
    waiters = [asyncio.ensure_future(_waiter(s)) for s in siblings]
    await wait_for(lambda: all(ph.is_waiting(s) for s in siblings))
    return owner, siblings, gate, waiters


async def test_the_owners_children_start_though_held_siblings_fill_the_cap(env):
    owner, siblings, gate, waiters = await _owner_among_held_siblings(env)
    kid_gate = asyncio.Event()
    out = await spawn(owner, [{"title": "Kid", "instruction": "Dig."}], report=True,
                      watch_join=False,
                      start_turn=starter([text("k"), DONE], gate=kid_gate, gate_after=1))
    kid = out["children"][0]
    # Started, not queued behind turns that are making no model calls.
    assert not kid.get("queued") and kid.get("turnId"), kid
    assert kid["conversationId"] in relay.active_conversation_ids()
    assert all(ph.is_waiting(s) for s in siblings) and not any(w.done() for w in waiters)
    kid_gate.set()
    await wait_for(lambda: _complete(kid["conversationId"]))
    ph.release()
    gate.set()
    await asyncio.wait_for(asyncio.gather(*waiters), 2.0)


async def test_a_hold_does_not_lapse_while_its_owners_children_are_queued(env, monkeypatch):
    owner, siblings, gate, waiters = await _owner_among_held_siblings(env)
    # A child waiting for a slot is the owner's pending work: the idle
    # clock does not run the hold down.  (Nothing here drains the queue.)
    sp._spawned_parent["kid-queued"] = owner
    sp._queue["kid-queued"] = {"root": "r", "parent": owner, "start": lambda *a: None}
    clock = [ph._mono() + ph.IDLE_RELEASE_SECONDS + 60]
    monkeypatch.setattr(ph, "_mono", lambda: clock[0])
    assert ph.is_active() and ph.should_wait(THIRD, launcher=None)
    sp._held.add("kid-queued")           # paused: not pending work
    clock[0] += ph.IDLE_RELEASE_SECONDS + 60
    assert not ph.is_active()            # nothing of the owner's left: it lapses
    sp._queue.pop("kid-queued")
    gate.set()
    await asyncio.wait_for(asyncio.gather(*waiters), 2.0)
