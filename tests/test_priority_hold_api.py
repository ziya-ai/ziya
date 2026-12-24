"""Hold other work / Release over the API (app/api/chats.py).

``POST /api/v1/chats/{id}/priority/{claim|release}`` and
``GET /api/v1/priority`` are what the composer control calls.  Asserted on
the responses and, across the seam, on what the gate then decides
(``priority_hold.should_wait``).
"""
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.utils import chat_spawn as sp
from app.utils import priority_hold as ph


@pytest.fixture
def client(tmp_path, monkeypatch):
    monkeypatch.setenv("ZIYA_HOME", str(tmp_path / "home"))
    ph._reset_for_tests()
    sp._reset_for_tests()
    monkeypatch.setattr(ph, "_active_ids", lambda: ["c1", "c2", "c3"])
    monkeypatch.setattr(ph, "title_of", lambda cid: {"c1": "Outage"}.get(cid, ""))
    from app.api.chats import router
    app = FastAPI()
    app.include_router(router)
    yield TestClient(app)
    ph._reset_for_tests()
    sp._reset_for_tests()


def test_status_with_no_hold_says_how_much_other_work_there_is(client):
    r = client.get("/api/v1/priority", params={"conversation": "c1"})
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["active"] is False and body["owner"] is None
    assert body["conversation"] == "c1" and body["mine"] is False and body["held"] is False
    assert body["others"] >= 2               # c2 and c3 are running


def test_claim_gives_the_conversation_priority_and_holds_the_others(client):
    r = client.post("/api/v1/chats/c1/priority/claim")
    assert r.status_code == 200, r.text
    mine = r.json()
    assert mine["active"] and mine["mine"] and not mine["held"] and mine["owner"] == "c1"
    # Across the seam: the gate now holds every other conversation.
    assert ph.should_wait("c2") and not ph.should_wait("c1")
    theirs = client.get("/api/v1/priority", params={"conversation": "c2"}).json()
    assert theirs["active"] and theirs["held"] and not theirs["mine"]
    # The title the held conversation shows; it is read after the claim.
    assert _label_becomes(client, "c2", "Outage")


def _label_becomes(client, conversation, label, timeout=5.0):
    import time
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if client.get("/api/v1/priority", params={"conversation": conversation}).json()["label"] == label:
            return True
        time.sleep(0.01)
    return False


def test_claim_does_not_wait_for_a_worker_thread(client, monkeypatch):
    """On a busy server every to_thread worker is occupied (stalls.log:
    "default executor did not start a job for 4s").  A claim queued behind
    them left the button disabled and doing nothing."""
    import asyncio

    def refused(*a, **k):
        raise AssertionError("the claim went through the loop's default executor")
    monkeypatch.setattr(asyncio, "to_thread", refused)
    r = client.post("/api/v1/chats/c1/priority/claim")
    assert r.status_code == 200, r.text
    assert r.json()["mine"] is True and ph.should_wait("c2")


def test_claim_answers_before_the_title_is_read(client, monkeypatch):
    import threading
    gate = threading.Event()

    def slow_title(cid):
        gate.wait(5.0)
        return "Outage"
    monkeypatch.setattr(ph, "title_of", slow_title)
    try:
        body = client.post("/api/v1/chats/c1/priority/claim").json()
        assert body["mine"] is True and body["label"] == ""      # held, title still being read
        assert ph.should_wait("c2")
    finally:
        gate.set()
    assert _label_becomes(client, "c2", "Outage")


def test_a_title_read_for_a_hold_that_ended_is_dropped(client):
    assert client.post("/api/v1/chats/c1/priority/claim").status_code == 200
    assert client.post("/api/v1/chats/c2/priority/claim").status_code == 200
    assert ph.set_label("c1", "Stale") is False
    assert ph.status()["label"] != "Stale"
    assert ph.set_label("c2", "Mine") is True and ph.status()["label"] == "Mine"


def test_release_from_any_conversation_ends_the_hold(client):
    assert client.post("/api/v1/chats/c1/priority/claim").status_code == 200
    r = client.post("/api/v1/chats/c2/priority/release")
    assert r.status_code == 200, r.text
    assert r.json()["active"] is False
    assert not ph.should_wait("c2") and not ph.should_wait("c3")


def test_another_conversation_can_take_priority(client):
    assert client.post("/api/v1/chats/c1/priority/claim").status_code == 200
    r = client.post("/api/v1/chats/c2/priority/claim")
    assert r.status_code == 200 and r.json()["mine"] is True
    assert ph.should_wait("c1") and not ph.should_wait("c2")


def test_an_unknown_action_is_refused_and_changes_nothing(client):
    assert client.post("/api/v1/chats/c1/priority/claim").status_code == 200
    assert client.post("/api/v1/chats/c2/priority/steal").status_code == 404
    assert ph.status()["owner"] == "c1"


def test_share_joins_the_hold_and_lets_nothing_else_go(client):
    assert client.post("/api/v1/chats/c1/priority/claim").status_code == 200
    assert ph.should_wait("c2")
    r = client.post("/api/v1/chats/c2/priority/share")
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["mine"] is True and body["held"] is False and body["owners"] == ["c1", "c2"]
    assert not ph.should_wait("c2") and not ph.should_wait("c1") and ph.should_wait("c3")
    assert client.get("/api/v1/priority", params={"conversation": "c3"}).json()["held"] is True


def test_leave_gives_up_one_share_and_keeps_the_hold(client):
    assert client.post("/api/v1/chats/c1/priority/claim").status_code == 200
    assert client.post("/api/v1/chats/c2/priority/share").status_code == 200
    r = client.post("/api/v1/chats/c2/priority/leave")
    assert r.status_code == 200, r.text
    assert r.json()["active"] is True and r.json()["held"] is True and r.json()["owners"] == ["c1"]
    assert ph.should_wait("c2") and ph.should_wait("c3") and not ph.should_wait("c1")


def test_the_owner_leaving_hands_the_hold_and_its_title_to_the_sharer(client, monkeypatch):
    monkeypatch.setattr(ph, "title_of", lambda cid: {"c1": "Outage", "c2": "Deploy"}.get(cid, ""))
    assert client.post("/api/v1/chats/c1/priority/claim").status_code == 200
    assert client.post("/api/v1/chats/c2/priority/share").status_code == 200
    r = client.post("/api/v1/chats/c1/priority/leave")
    assert r.status_code == 200 and r.json()["owner"] == "c2" and r.json()["held"] is True
    assert _label_becomes(client, "c3", "Deploy")
    assert client.post("/api/v1/chats/c2/priority/leave").json()["active"] is False
