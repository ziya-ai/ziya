"""Priority hold (app/utils/priority_hold.py): one conversation goes first.

Reported 2026-12-11: on a busy server there was no way to make everything
else wait while one conversation was being worked.  The per-tree Pause
reaches only supervised children, and cancels their turns.

These are the module's rules and its seam with the spawn queue.  The gate
in the model loop is tests/test_priority_hold_gate.py; the Task block time
budget is tests/test_priority_hold_task_budget.py.
"""
import asyncio

import pytest

from app.context import reset_usage_attribution, set_usage_attribution
from app.utils import chat_spawn as sp
from app.utils import priority_hold as ph

OWNER, OTHER, KID, GRANDKID = "conv-owner", "conv-other", "conv-kid", "conv-grandkid"


@pytest.fixture(autouse=True)
def _clean(monkeypatch):
    ph._reset_for_tests()
    sp._reset_for_tests()
    monkeypatch.setattr(ph, "POLL_SECONDS", 0.01)
    monkeypatch.setattr(ph, "_active_ids", lambda: [])
    yield
    ph._reset_for_tests()
    sp._reset_for_tests()


async def _collect(conversation_id, **kw):
    return [ev async for ev in ph.wait(conversation_id, **kw)]


async def _until(cond, timeout=2.0):
    loop = asyncio.get_event_loop()
    end = loop.time() + timeout
    while not cond():
        assert loop.time() < end, "the condition never became true"
        await asyncio.sleep(0.005)


# ── who waits ─────────────────────────────────────────────────────────────

def test_without_a_hold_nothing_waits():
    assert not ph.should_wait(OTHER)
    st = ph.status(OTHER)
    assert st["active"] is False and st["owner"] is None and st["held"] is False


def test_every_other_conversation_waits_and_the_owner_does_not():
    ph.claim(OWNER, label="Outage")
    assert ph.should_wait(OTHER)
    assert not ph.should_wait(OWNER)
    assert not ph.should_wait(None)          # a turn with no conversation cannot be named
    mine, theirs = ph.status(OWNER), ph.status(OTHER)
    assert mine["active"] and mine["mine"] and not mine["held"] and mine["label"] == "Outage"
    assert theirs["active"] and not theirs["mine"] and theirs["held"]
    assert theirs["owner"] == OWNER and theirs["label"] == "Outage"


def test_conversations_the_owner_spawned_are_its_work_at_any_depth():
    sp._spawned_parent[KID] = OWNER
    sp._spawned_parent[GRANDKID] = KID
    sp._spawned_parent["conv-stranger-kid"] = OTHER
    ph.claim(OWNER)
    assert not ph.should_wait(KID) and not ph.should_wait(GRANDKID)
    assert ph.should_wait("conv-stranger-kid")
    st = ph.status(KID)
    assert st["held"] is False and st["mine"] is False


def test_a_task_run_is_held_unless_the_owner_launched_it():
    ph.claim(OWNER)
    token = set_usage_attribution({"source": "task", "run_id": "run-1", "block_id": "b",
                                   "conversation_id": OWNER})
    try:
        assert not ph.should_wait("run-1")
        # The spawn queue judges by lineage alone, whatever context drains it.
        assert ph.should_wait("run-1", launcher=None)
    finally:
        reset_usage_attribution(token)
    token = set_usage_attribution({"source": "task", "run_id": "run-2", "block_id": "b",
                                   "conversation_id": OTHER})
    try:
        assert ph.should_wait("run-2")
    finally:
        reset_usage_attribution(token)
    assert ph.should_wait("run-3")           # scheduled: launched from no conversation


def test_has_priority_is_the_owner_and_its_work_and_nobody_without_a_hold():
    import contextvars
    from app.context import set_conversation_id
    sp._spawned_parent[KID] = OWNER
    assert not ph.has_priority(OWNER)        # no hold: nobody has priority
    ph.claim(OWNER)
    assert ph.has_priority(OWNER) and ph.has_priority(KID)
    assert not ph.has_priority(OTHER) and not ph.has_priority("")

    def in_turn_of(conversation_id):
        """What a turn of that conversation is told, asked with no argument.
        In a context of its own, so the id does not outlive the test."""
        def ask():
            set_conversation_id(conversation_id)
            return ph.has_priority()
        return contextvars.copy_context().run(ask)

    assert in_turn_of(OWNER) and not in_turn_of(OTHER)
    ph.release()
    assert not in_turn_of(OWNER)


def test_registered_work_of_the_owner_is_exempt():
    ph.note_parent("delegate-conv", OWNER)
    ph.note_parent("delegate-of-other", OTHER)
    ph.claim(OWNER)
    assert not ph.should_wait("delegate-conv")
    assert ph.should_wait("delegate-of-other")


# ── the wait ──────────────────────────────────────────────────────────────

async def test_a_waiting_turn_is_held_until_release_and_says_so():
    ph.claim(OWNER)
    task = asyncio.ensure_future(_collect(OTHER, key="k1"))
    await _until(lambda: ph.is_waiting("k1"))
    await asyncio.sleep(0.05)                # several polls
    assert not task.done()
    assert ph.status()["waiting"] == [OTHER]
    assert ph.waited_seconds("k1") > 0       # the wait in progress counts
    ph.release()
    events = await asyncio.wait_for(task, 2)
    assert events[0] == {"type": "processing_state", "state": "held_for_priority"}
    assert events[-1] == {"type": "processing_state", "state": "awaiting_model_response"}
    assert not ph.is_waiting("k1") and ph.status()["waiting"] == []
    assert ph.waited_seconds("k1") >= 0.05


async def test_a_turn_that_need_not_wait_yields_nothing():
    assert await _collect(OTHER) == []
    ph.claim(OWNER)
    assert await _collect(OWNER) == []
    assert ph.waited_seconds(OWNER) == 0.0


async def test_the_wait_ends_when_the_turn_is_cancelled():
    ph.claim(OWNER)
    stop = []
    task = asyncio.ensure_future(_collect(OTHER, cancelled=lambda: bool(stop)))
    await _until(lambda: ph.is_waiting(OTHER))
    stop.append(1)
    await asyncio.wait_for(task, 2)
    assert ph.should_wait(OTHER), "cancelling a waiter must not release the hold"
    assert not ph.is_waiting(OTHER)


async def test_a_task_cancelled_at_the_gate_leaves_no_waiter_behind():
    ph.claim(OWNER)
    task = asyncio.ensure_future(_collect(OTHER))
    await _until(lambda: ph.is_waiting(OTHER))
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert not ph.is_waiting(OTHER) and ph.status()["waiting"] == []


async def test_taking_priority_lets_the_new_owner_through_and_holds_the_old_one():
    ph.claim(OWNER)
    task = asyncio.ensure_future(_collect(OTHER))
    await _until(lambda: ph.is_waiting(OTHER))
    ph.claim(OTHER)
    await asyncio.wait_for(task, 2)
    assert ph.should_wait(OWNER) and not ph.should_wait(OTHER)


async def test_a_long_wait_sends_heartbeats(monkeypatch):
    monkeypatch.setattr(ph, "HEARTBEAT_SECONDS", 0.02)
    ph.claim(OWNER)
    task = asyncio.ensure_future(_collect(OTHER))
    await asyncio.sleep(0.15)
    ph.release()
    events = await asyncio.wait_for(task, 2)
    assert {"type": "heartbeat", "heartbeat": True} in events


# ── a forgotten hold ──────────────────────────────────────────────────────

def test_a_forgotten_hold_releases_itself_once_the_owner_is_idle(monkeypatch):
    clock = [1000.0]
    monkeypatch.setattr(ph, "_mono", lambda: clock[0])
    ph.claim(OWNER)
    clock[0] += ph.IDLE_RELEASE_SECONDS - 1
    assert ph.should_wait(OTHER)
    clock[0] += 2
    assert not ph.should_wait(OTHER)
    assert ph.status()["active"] is False


def test_the_hold_stays_while_the_owner_or_its_children_are_working(monkeypatch):
    clock = [1000.0]
    monkeypatch.setattr(ph, "_mono", lambda: clock[0])
    sp._spawned_parent[KID] = OWNER
    ph.claim(OWNER)
    monkeypatch.setattr(ph, "_active_ids", lambda: [KID])      # the owner waits on its child
    clock[0] += ph.IDLE_RELEASE_SECONDS * 3
    assert ph.should_wait(OTHER)
    monkeypatch.setattr(ph, "_active_ids", lambda: [OTHER])    # only a stranger is running
    clock[0] += ph.IDLE_RELEASE_SECONDS + 1
    assert not ph.should_wait(OTHER)


def test_each_model_call_of_the_owner_restarts_the_idle_clock(monkeypatch):
    clock = [1000.0]
    monkeypatch.setattr(ph, "_mono", lambda: clock[0])
    ph.claim(OWNER)
    for _ in range(4):
        clock[0] += ph.IDLE_RELEASE_SECONDS - 1
        assert not ph.should_wait(OWNER)     # the owner's turn reaches the gate
    assert ph.should_wait(OTHER)


# ── the spawn queue ───────────────────────────────────────────────────────

async def test_queued_children_are_not_started_while_held_and_start_on_release():
    started = []

    def start(cid, trigger):
        started.append(cid)

    for cid, parent, root in (("q-mine", OWNER, "root-mine"), ("q-other", OTHER, "root-other")):
        sp._spawned_parent[cid] = parent
        sp._root_cap[root] = 2
        sp._queue[cid] = {"root": root, "parent": parent, "start": start}
    ph.claim(OWNER)
    assert await sp.drain_queue(active_ids=lambda: []) == ["q-mine"]
    assert started == ["q-mine"] and list(sp._queue) == ["q-other"]    # it keeps its place
    ph.release()                             # release asks for a drain itself
    await _until(lambda: started == ["q-mine", "q-other"])
    assert not sp._queue


# ── what the composer reads ───────────────────────────────────────────────

def test_status_counts_the_other_work_a_hold_would_stop(monkeypatch):
    from app.agents import live_runs
    sp._spawned_parent[KID] = OWNER
    monkeypatch.setattr(ph, "_active_ids", lambda: [OWNER, KID, OTHER, "conv-third"])
    monkeypatch.setattr(live_runs, "live_run_ids", lambda: ["run-1"])
    assert ph.status(OWNER)["others"] == 3   # two foreign turns and a run; not its own child
    assert "others" not in ph.status()


async def test_status_says_how_much_other_work_has_not_reached_the_gate_yet(monkeypatch):
    # Reported 2026-12-25: "N waiting" grew slowly and nothing said how much
    # was still finishing a response before the hold had taken full effect.
    from app.agents import live_runs
    sp._spawned_parent[KID] = OWNER
    monkeypatch.setattr(ph, "_gate_bound_ids", lambda: [OWNER, KID, OTHER, "conv-third"])
    monkeypatch.setattr(live_runs, "live_run_ids", lambda: ["run-mine", "run-other"])
    monkeypatch.setattr(live_runs, "run_meta", lambda rid: {
        "run-mine": {"conversation_id": OWNER}, "run-other": {"conversation_id": OTHER}}[rid])
    assert ph.status()["running"] == 0                # no hold: nothing is draining
    ph.claim(OWNER)
    # Two foreign turns and the foreign run; not the owner, its child or its run.
    assert ph.status(OWNER)["running"] == 3 and ph.still_running() == 3
    waiter = asyncio.ensure_future(_collect(OTHER))
    await _until(lambda: ph.status()["waiting"] == [OTHER])
    assert ph.status()["running"] == 2                # at the gate: waiting, not running
    ph.release()
    await waiter
    assert ph.status()["running"] == 0


def test_a_turn_parked_for_apply_is_not_counted_as_still_running(monkeypatch):
    from app.agents import chat_turn_relay as relay
    monkeypatch.setattr(relay, "restart_blocking_conversation_ids", lambda: [OTHER])
    monkeypatch.setattr(relay, "active_conversation_ids", lambda: [OTHER, "conv-parked"])
    ph.claim(OWNER)
    assert ph.still_running() == 1


def test_the_title_shown_to_held_conversations_comes_from_the_record(monkeypatch):
    from app.utils import chat_post
    records = {OWNER: ("project-1", {"title": "Outage in us-west"})}
    monkeypatch.setattr(chat_post, "_load", lambda cid: records.get(cid))
    assert ph.title_of(OWNER) == "Outage in us-west"
    assert ph.title_of("conv-unknown") == ""

    def broken(cid):
        raise OSError("unreadable")

    monkeypatch.setattr(chat_post, "_load", broken)
    assert ph.title_of(OWNER) == ""          # the notice then says "Another conversation"


# ── sharing the hold ──────────────────────────────────────────────────────
# Reported 2026-12-23: a held conversation could only Take priority (which
# holds the previous owner) or Release (which lets everything go).

SHARER, THIRD = "conv-sharer", "conv-third"


def test_sharing_lets_a_second_conversation_through_and_keeps_the_rest_held():
    ph.claim(OWNER, label="Outage")
    assert ph.should_wait(SHARER)                     # held before it shares
    st = ph.share(SHARER)
    assert st["mine"] and not st["held"] and st["owners"] == [OWNER, SHARER]
    assert st["owner"] == OWNER and st["label"] == "Outage"
    assert not ph.should_wait(SHARER) and not ph.should_wait(OWNER)
    assert ph.should_wait(THIRD)                      # nothing else was let go
    assert ph.has_priority(SHARER) and not ph.has_priority(THIRD)
    ph.share(SHARER)                                  # twice is once
    assert ph.status()["owners"] == [OWNER, SHARER]


def test_the_work_of_a_sharer_is_exempt_too():
    sp._spawned_parent[KID] = SHARER
    ph.claim(OWNER)
    assert ph.should_wait(KID)
    ph.share(SHARER)
    assert not ph.should_wait(KID)
    assert ph.status(KID)["held"] is False and ph.status(KID)["mine"] is False


def test_sharing_with_no_hold_takes_it():
    st = ph.share(SHARER, label="Mine")
    assert st["active"] and st["mine"] and st["owners"] == [SHARER] and st["label"] == "Mine"
    assert ph.should_wait(OTHER)


def test_a_sharer_can_leave_without_releasing_the_rest():
    ph.claim(OWNER)
    ph.share(SHARER)
    st = ph.leave(SHARER)
    assert st["active"] and st["held"] and not st["mine"] and st["owners"] == [OWNER]
    assert ph.should_wait(SHARER) and ph.should_wait(THIRD) and not ph.should_wait(OWNER)
    assert ph.leave(THIRD)["owners"] == [OWNER]       # one that never shared changes nothing


def test_when_the_owner_leaves_the_sharer_keeps_the_hold_and_the_last_one_ends_it():
    ph.claim(OWNER, label="Outage")
    ph.share(SHARER)
    st = ph.leave(OWNER)
    assert st["active"] and st["owner"] == SHARER and st["held"] and st["label"] == ""
    assert ph.should_wait(OWNER) and ph.should_wait(THIRD) and not ph.should_wait(SHARER)
    assert ph.set_label(SHARER, "Now mine") and ph.status()["label"] == "Now mine"
    assert ph.leave(SHARER)["active"] is False
    assert not ph.should_wait(THIRD)


def test_taking_priority_or_releasing_ends_every_share():
    ph.claim(OWNER)
    ph.share(SHARER)
    ph.claim(THIRD)
    assert ph.status()["owners"] == [THIRD]
    assert ph.should_wait(OWNER) and ph.should_wait(SHARER)
    ph.share(SHARER)
    ph.release()
    assert ph.status()["owners"] == [] and not ph.should_wait(OWNER)
    ph.claim(OWNER)
    assert ph.should_wait(SHARER)                     # the old share did not survive


def test_the_hold_stays_while_only_a_sharer_is_working(monkeypatch):
    clock = [1000.0]
    monkeypatch.setattr(ph, "_mono", lambda: clock[0])
    ph.claim(OWNER)
    ph.share(SHARER)
    monkeypatch.setattr(ph, "_active_ids", lambda: [SHARER])
    clock[0] += ph.IDLE_RELEASE_SECONDS + 60
    assert ph.is_active() and ph.should_wait(THIRD)
    monkeypatch.setattr(ph, "_active_ids", lambda: [])
    clock[0] += ph.IDLE_RELEASE_SECONDS + 60
    assert not ph.is_active() and not ph.should_wait(THIRD)


async def test_a_waiting_turn_goes_on_when_its_conversation_shares():
    ph.claim(OWNER)
    task = asyncio.ensure_future(_collect(SHARER))
    await _until(lambda: ph.is_waiting(SHARER))
    ph.share(SHARER)
    events = await asyncio.wait_for(task, 2.0)
    assert events[0]["state"] == ph.PROCESSING_STATE
    assert events[-1]["state"] == "awaiting_model_response"
    assert ph.is_active() and ph.should_wait(THIRD)
