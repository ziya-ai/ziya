"""Tree status for a person (app/utils/spawn_digest.py), read through the
real composer route.

Reported 2026-12-06: children of a spawn tree work for hours or days and
the top-level parent hears nothing until a join wake, so a person cannot
tell a tree that is making progress from one that is stuck.  A record's
lastActiveAt moves only on a message, so it alone makes a busy tree look
idle; the tests pair each such record with the activity that says otherwise.
"""
import time

import httpx
import pytest
from fastapi import FastAPI

import app.agents.chat_turn_relay as relay
from app.api.chats import router
from app.utils import spawn_digest as sd
from app.utils import spawn_join as sj
from app.utils import spawn_supervisor as sup

DAY = 86400.0


@pytest.fixture
def tree(monkeypatch, tmp_path):
    monkeypatch.setenv("ZIYA_HOME", str(tmp_path))
    monkeypatch.setattr(sj, "_joins", {})
    monkeypatch.setattr(sj, "_aliases", {})
    monkeypatch.setattr(sj, "_turn_modes", {})
    for hook in ("on_register", "on_change", "on_addendum", "on_transfer"):
        monkeypatch.setattr(sup, hook, lambda *a, **k: None)
    monkeypatch.setattr(sj, "_default_active", lambda: ["g1"])
    now = time.time()
    frames = {"g1": (now - 30, ["tool:job_wait"])}
    records = {"a": (now - 3 * DAY) * 1000, "b": (now - 2 * DAY) * 1000}
    reads = []

    def record_at(cid):
        reads.append(cid)
        return sd._seconds(records.get(cid))

    monkeypatch.setattr(sd, "_default_frame", lambda cid: frames.get(cid))
    monkeypatch.setattr(sd, "_default_record_at", record_at)
    sd._reset_for_tests()
    # root
    #   a (waiting on its own children)      b (ended, no report)
    #     g1 (running, in a tool call)   g2 (queued)
    sj.register("root", [{"conversationId": "a", "title": "Avenue A"},
                         {"conversationId": "b", "title": "Avenue B"}], watch=False)
    sj.register("a", [{"conversationId": "g1", "title": "Deep one"},
                      {"conversationId": "g2", "title": "Deep two", "queued": True}], watch=False)
    yield {"now": now, "reads": reads}
    sd._reset_for_tests()


async def _wait(cid):
    app = FastAPI()
    app.include_router(router)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app),
                                 base_url="http://test") as client:
        response = await client.get(f"/api/v1/chats/{cid}/supervisor/wait")
    assert response.status_code == 200
    return response.json()


@pytest.mark.asyncio
async def test_an_active_grandchild_shows_through_parents_whose_records_are_days_old(tree):
    body = await _wait("root")
    assert body["remaining"] == 2                          # the count is unchanged
    nodes = body["tree"]["nodes"]
    assert [n["id"] for n in nodes] == ["a", "g1", "g2", "b"]
    assert [(n["depth"], n["parent"]) for n in nodes] == [
        (1, "root"), (2, "a"), (2, "a"), (1, "root")]
    by_id = {n["id"]: n for n in nodes}
    assert {i: n["state"] for i, n in by_id.items()} == {
        "a": "waiting", "g1": "running", "g2": "queued", "b": "silent"}
    # Control: on its record alone the tree's newest activity is two days old.
    assert by_id["a"]["activityAt"] == pytest.approx((tree["now"] - 3 * DAY) * 1000, abs=2)
    assert by_id["b"]["activityAt"] == pytest.approx((tree["now"] - 2 * DAY) * 1000, abs=2)
    # The running grandchild is half a minute old, and it is the tree's latest.
    assert by_id["g1"]["activityAt"] == pytest.approx((tree["now"] - 30) * 1000, abs=2)
    assert by_id["g1"]["held"] == ["tool:job_wait"]
    assert body["tree"]["latest"] == {"id": "g1", "title": "Deep one",
                                      "at": by_id["g1"]["activityAt"]}
    assert by_id["g2"]["activityAt"] is None
    assert body["tree"]["counts"] == {"waiting": 1, "running": 1, "queued": 1, "silent": 1}


@pytest.mark.asyncio
async def test_a_read_creates_nothing_and_reads_each_record_once(tree):
    assert (await _wait("b"))["tree"] is None              # waits on no children
    assert (await _wait("unknown"))["tree"] is None
    await _wait("root")
    await _wait("root")
    assert set(sj._joins) == {"root", "a"}
    # g1 is known from its turn and is never read; a, g2 and b once each.
    assert sorted(tree["reads"]) == ["a", "b", "g2"]


@pytest.mark.asyncio
async def test_reports_turn_ends_and_supervisor_actions_count_as_activity(tree):
    sj.note_report("b", "root")                            # b posts its findings
    sup.note_turn_end("a")                                 # a's turn ends
    sup._log("root", "poked", node="g2", cause="died")     # the supervisor acts on g2
    sup._log("root", "outage", kind="auth")                # on no node
    body = await _wait("root")
    by_id = {n["id"]: n for n in body["tree"]["nodes"]}
    for cid in ("a", "b", "g2"):
        assert by_id[cid]["activityAt"] >= int(tree["now"] * 1000) - 1000, cid
    assert by_id["b"]["state"] == "reported"
    recent = body["tree"]["recent"]
    assert [(r["action"], r["node"], r["title"]) for r in recent] == [
        ("poked", "g2", "Deep two"), ("outage", None, "")]
    assert recent[0]["cause"] == "died"


@pytest.mark.asyncio
async def test_a_mid_tree_conversation_sees_only_its_own_subtree(tree):
    sup._log("root", "poked", node="b", cause="incomplete")
    sup._log("root", "poked", node="g1", cause="died")
    sup._log("root", "outage", kind="auth")
    body = await _wait("a")
    assert body["remaining"] == 2
    assert [n["id"] for n in body["tree"]["nodes"]] == ["g1", "g2"]
    assert [r["node"] for r in body["tree"]["recent"]] == ["g1"]


def test_the_relay_reports_the_last_frame_of_any_running_turn(monkeypatch):
    monkeypatch.setattr(relay, "_turns", {})
    assert relay.frame_info("c") is None
    turn = relay._Turn("c", None)                          # a browser turn, not server-authored
    relay._turns["c"] = turn
    turn.holds.add("tool:job_wait")
    assert relay.frame_info("c") == (turn.last_frame_at, ["tool:job_wait"])
    assert relay.idle_info("c") is None                    # control: the supervisor's view skips it
    turn.done = True
    assert relay.frame_info("c") is None
