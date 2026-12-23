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
