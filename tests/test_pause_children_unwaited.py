"""Pause children reaches running children no join is waiting on.

Reported 2026-12-20: Pause children on a parent whose children were all
"Processing…" answered 409 "no supervised child conversations still
working; there is nothing to pause".  Pause looked only at the joins this
server holds in memory; Stop also reads the records (2026-12-08,
tests/test_stop_children_from_records.py).  A child spawned without
``report``, or resumed outside any tree after a restart, could be stopped
and not paused.

Such a child is now held as a tree of one (``_Root.paused``), as a turn cut
off by a server stop is: Resume lifts the hold and the next pass carries
the turn on with no restart counted.
"""
import asyncio
import json

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.utils import chat_spawn
from app.utils import spawn_join as sj
from app.utils import spawn_supervisor as sup


@pytest.fixture
def env(tmp_path, monkeypatch):
    home = tmp_path / ".ziya"
    chats = home / "projects" / "p1" / "chats"
    chats.mkdir(parents=True)

    def record(cid, parent=None):
        rec = {"id": cid, "title": cid, "createdAt": 1, "lastActiveAt": 9_000_000_000_000,
               "messages": []}
        if parent:
            rec["spawnedBy"] = parent
        (chats / f"{cid}.json").write_text(json.dumps(rec))

    record("P")
    record("kid", "P")
    record("grandkid", "kid")
    record("finished", "P")
    record("unrelated")
    monkeypatch.setenv("ZIYA_HOME", str(home))
    from app.storage import chat_index
    chat_index.invalidate()
    sj._reset_for_tests()                      # a restarted server: nothing in memory
    sup._roots.clear()
    chat_spawn._reset_for_tests()
    # The sweep and requested passes use the real model path; the tests run
    # their own passes.
    monkeypatch.setattr(sup, "ensure_loop", lambda: None)
    monkeypatch.setattr(sup, "request_pass", lambda: None)
    running = ["kid", "grandkid", "unrelated"]
    cancelled = []

    async def cancel(conversation_id, reason):
        cancelled.append((conversation_id, reason))
        if conversation_id in running:
            running.remove(conversation_id)
            return True
        return False

    from app.agents import chat_turn_relay
    monkeypatch.setattr(chat_turn_relay, "cancel_turn", cancel)
    monkeypatch.setattr(sj, "_default_active", lambda: list(running))
    from app.api.chats import router
    app = FastAPI()
    app.include_router(router)
    yield TestClient(app), running, cancelled
    sup._roots.clear()
    sj._reset_for_tests()
    chat_spawn._reset_for_tests()
    chat_index.invalidate()


def _pass(running, now=1000.0):
    """One supervisor pass; the cut turns are the records' last word."""
    poked = []

    async def outcome(cid):
        return {"status": "interrupted"}

    async def poke(cid, cause, body, mode):
        poked.append((cid, cause))
        running.append(cid)

    async def wake(join, notice, final):
        pass

    async def work(cid):
        return []

    asyncio.run(sup.run_pass(now=now, active_ids=lambda: list(running), wake=wake, poke=poke,
                             judge=sup.no_judge, outcome=outcome, work=work))
    return poked


def test_pause_cuts_running_children_no_tree_holds_and_resume_carries_them_on(env):
    tc, running, cancelled = env
    assert tc.get("/api/v1/chats/P/supervisor/wait").json()["remaining"] == 0   # no join

    r = tc.post("/api/v1/chats/P/supervisor/children/pause")
    assert r.status_code == 200, r.text                # was 409 "nothing to pause"
    body = r.json()
    assert body["paused"] == ["kid", "grandkid"] and body["turnsCut"] == ["kid", "grandkid"]
    assert body["notPaused"] == []
    # Cut with the pause reason (recorded "interrupted", not "stopped").
    assert cancelled == [("kid", sup.PAUSE_REASON), ("grandkid", sup.PAUSE_REASON)]
    assert running == ["unrelated"]                    # not a conversation outside the tree
    assert sup._is_paused("kid") and sup._is_paused("grandkid")

    # While paused, a pass starts nothing and does not drop the hold.
    assert _pass(running) == []
    assert sup._is_paused("kid") and running == ["unrelated"]

    # A second Pause has nothing left to pause.
    again = tc.post("/api/v1/chats/P/supervisor/children/pause")
    assert again.status_code == 409 and "nothing to pause" in again.json()["detail"]

    r = tc.post("/api/v1/chats/P/supervisor/children/resume")
    assert r.status_code == 200, r.text
    assert sorted(r.json()["resumed"]) == ["grandkid", "kid"]
    assert not sup._is_paused("kid")
    # The next pass carries each cut turn on, as "paused": no restart counted.
    assert sorted(_pass(running)) == [("grandkid", "paused"), ("kid", "paused")]
    assert sorted(running) == ["grandkid", "kid", "unrelated"]
    assert tc.post("/api/v1/chats/P/supervisor/children/resume").status_code == 409


def test_the_hold_survives_a_restart(env):
    tc, running, _cancelled = env
    assert tc.post("/api/v1/chats/P/supervisor/children/pause").status_code == 200
    saved = json.loads(sup._state_path("kid").read_text())["rootState"]
    assert saved["paused"] is True and saved["pauseCut"] is True and saved["lone"] is True


def test_stop_ends_a_paused_child_for_good(env):
    tc, running, _cancelled = env
    assert tc.post("/api/v1/chats/P/supervisor/children/pause").status_code == 200
    r = tc.post("/api/v1/chats/P/supervisor/children/stop")
    assert r.status_code == 200, r.text
    assert sorted(r.json()["children"]) == ["grandkid", "kid"]
    assert "kid" not in sup._roots and "grandkid" not in sup._roots
    assert _pass(running) == []                        # nothing carries them on
    assert tc.post("/api/v1/chats/P/supervisor/children/resume").status_code == 409


def test_nothing_running_is_still_refused(env):
    tc, running, cancelled = env
    running[:] = ["unrelated"]
    r = tc.post("/api/v1/chats/P/supervisor/children/pause")
    assert r.status_code == 409 and "nothing to pause" in r.json()["detail"]
    assert cancelled == [] and running == ["unrelated"]
    assert tc.post("/api/v1/chats/unrelated/supervisor/children/pause").status_code == 409


def test_running_children_whose_nodes_are_settled_are_paused(env):
    """Reported 2026-12-21: 112 children shown running, Pause answered
    "nothing to pause".  A child the join has settled (given up on, stopped,
    or done after its report) and that runs a turn all the same is shown
    "running" by the tree and was in neither of pause's lists."""
    from collections import OrderedDict
    from app.utils import spawn_digest
    tc, running, cancelled = env
    running[:] = ["kid", "finished", "unrelated"]
    sj._joins["P"] = sj._Join("P", OrderedDict(
        kid=sj._Child(title="kid", failed=True, reason="stopped by the user"),
        finished=sj._Child(title="finished", reported=True, after="done")), root_id="P")
    sup._roots["P"] = sup._Root("P")
    # What the wait line shows: both running.
    assert spawn_digest.digest("P", active=list(running))["counts"] == {"running": 2}

    r = tc.post("/api/v1/chats/P/supervisor/children/pause")
    assert r.status_code == 200, r.text                # was 409 "nothing to pause"
    body = r.json()
    assert sorted(body["paused"]) == ["finished", "kid"] == sorted(body["turnsCut"])
    assert sorted(c for c, _r in cancelled) == ["finished", "kid"]
    assert {reason for _c, reason in cancelled} == {sup.PAUSE_REASON}
    assert running == ["unrelated"]
    assert {"finished", "kid"} <= set(tc.get("/api/v1/supervisor/paused").json()["paused"])
    assert _pass(running) == [] and running == ["unrelated"]   # held, not restarted

    r = tc.post("/api/v1/chats/P/supervisor/children/resume")
    assert r.status_code == 200, r.text
    assert sorted(r.json()["resumed"]) == ["finished", "kid"]
    assert sorted(_pass(running)) == [("finished", "paused"), ("kid", "paused")]
    assert sorted(running) == ["finished", "kid", "unrelated"]


def test_the_tree_is_held_before_the_record_scan_runs(env, monkeypatch):
    """Asked for 2026-12-21: pause has to take hold on an overloaded server.
    The record scan waits for a worker thread; what the server holds in
    memory is paused and cut before it, not after."""
    from collections import OrderedDict
    tc, running, cancelled = env
    running[:] = ["kid", "grandkid", "unrelated"]
    sj._joins["P"] = sj._Join("P", OrderedDict(kid=sj._Child(title="kid")), root_id="P")
    sup._roots["P"] = sup._Root("P")
    seen = {}
    real = sup._record_descendants

    def scan(node_id, storage=None):
        seen["paused"] = sj._joins["P"].children["kid"].paused
        seen["cancelled"] = [c for c, _r in cancelled]
        return real(node_id, storage)

    monkeypatch.setattr(sup, "_record_descendants", scan)
    r = tc.post("/api/v1/chats/P/supervisor/children/pause")
    assert r.status_code == 200, r.text
    assert seen == {"paused": True, "cancelled": ["kid"]}       # before the scan
    # The scan still adds what only the records know.
    assert r.json()["paused"] == ["kid", "grandkid"] == r.json()["turnsCut"]


def test_a_cancel_that_raises_does_not_stop_the_others(env, monkeypatch):
    from app.agents import chat_turn_relay
    tc, running, cancelled = env
    inner = chat_turn_relay.cancel_turn

    async def flaky(conversation_id, reason):
        if conversation_id == "kid":
            raise RuntimeError("boom")
        return await inner(conversation_id, reason)

    monkeypatch.setattr(chat_turn_relay, "cancel_turn", flaky)
    r = tc.post("/api/v1/chats/P/supervisor/children/pause")
    assert r.status_code == 200, r.text
    assert r.json()["paused"] == ["grandkid"] and r.json()["notPaused"] == ["kid"]


def test_pause_reaches_every_depth(env):
    """Asked 2026-12-21: children of children of children.  Four levels of
    joins in memory, plus a level only the records know (grandkid)."""
    from collections import OrderedDict
    tc, running, cancelled = env
    chain = ["kid", "d2", "d3", "d4"]
    for parent, child in zip(["P"] + chain, chain):
        sj._joins[parent] = sj._Join(parent, OrderedDict(
            [(child, sj._Child(title=child))]), root_id="P")
    sup._roots["P"] = sup._Root("P")
    running[:] = ["d2", "d4", "grandkid", "unrelated"]     # kid and d3 only wait

    r = tc.post("/api/v1/chats/P/supervisor/children/pause")
    assert r.status_code == 200, r.text
    assert sorted(r.json()["paused"]) == ["d2", "d3", "d4", "grandkid", "kid"]
    assert sorted(r.json()["turnsCut"]) == ["d2", "d4", "grandkid"]
    assert running == ["unrelated"]
    assert all(sup._is_paused(c) for c in chain + ["grandkid"])
    assert _pass(running) == [] and running == ["unrelated"]

    r = tc.post("/api/v1/chats/P/supervisor/children/resume")
    assert sorted(r.json()["resumed"]) == ["d2", "d3", "d4", "grandkid", "kid"]
    # Pausing a row pauses it and what is under it, not what is above.
    r = tc.post("/api/v1/chats/d2/supervisor/branch/pause")
    assert r.status_code == 200, r.text
    assert sorted(r.json()["paused"]) == ["d2", "d3", "d4"] and not sup._is_paused("kid")
