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
    assert theirs["label"] == "Outage"       # the title the held conversation shows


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
