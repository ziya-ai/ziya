"""Pause all / Resume all / Stop all reach the children the wait line shows.

Reported 2026-12-08: both buttons answered 409 while the wait line said
"Waiting for N children".  The wait line reads the join under the
conversation's own id; the controls first followed ``spawn_join._current``
to the conversation that took over its role, and found no children there.
"""
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.utils import spawn_join as sj
from app.utils import spawn_supervisor as sup


@pytest.fixture
def client(tmp_path, monkeypatch):
    monkeypatch.setenv("ZIYA_HOME", str(tmp_path / "home"))
    sj._reset_for_tests()
    cancelled = []
    running = ["kid1", "kid2"]

    async def cancel(conversation_id, reason):
        cancelled.append((conversation_id, reason))
        if conversation_id in running:               # a cancelled turn is no longer running
            running.remove(conversation_id)
        return True

    from app.agents import chat_turn_relay
    monkeypatch.setattr(chat_turn_relay, "cancel_turn", cancel)
    monkeypatch.setattr(sj, "_default_active", lambda: list(running))
    from app.api.chats import router
    app = FastAPI()
    app.include_router(router)
    yield TestClient(app), cancelled
    sj._reset_for_tests()


def _spawned_after_its_role_moved():
    # A join left under a conversation whose role has moved: what register
    # produced before it followed the role, and what saved state from then
    # still restores.
    sj.register("OLD", [{"conversationId": "kid1", "title": "k1"},
                        {"conversationId": "kid2", "title": "k2"}], watch=False)
    sj._aliases["OLD"] = "NEW"


def test_the_controls_act_on_the_children_the_wait_line_counts(client):
    tc, cancelled = client
    _spawned_after_its_role_moved()
    base = "/api/v1/chats/OLD/supervisor"
    assert tc.get(f"{base}/wait").json()["remaining"] == 2      # what the user saw

    paused = tc.post(f"{base}/children/pause")
    assert paused.status_code == 200, paused.text
    assert paused.json()["paused"] == ["kid1", "kid2"]
    assert [c for c, _ in cancelled] == ["kid1", "kid2"]
    tree = tc.get(f"{base}/wait").json()["tree"]
    assert [n["state"] for n in tree["nodes"]] == ["paused", "paused"]

    resumed = tc.post(f"{base}/children/resume")
    assert resumed.status_code == 200 and resumed.json()["resumed"] == ["kid1", "kid2"]

    stopped = tc.post(f"{base}/children/stop")
    assert stopped.status_code == 200, stopped.text
    assert stopped.json()["children"] == ["kid1", "kid2"]
    assert stopped.json()["settled"] == ["kid1", "kid2"]
    assert tc.get(f"{base}/wait").json()["remaining"] == 0


def test_a_conversation_without_children_of_its_own_still_follows_its_continuation(client):
    tc, _ = client
    sj.register("A", [{"conversationId": "kid1", "title": "k1"}], watch=False)
    sj.transfer("A", "B")                           # the join moved with the role
    stopped = tc.post("/api/v1/chats/A/supervisor/children/stop")
    assert stopped.status_code == 200, stopped.text
    assert stopped.json()["node"] == "B" and stopped.json()["children"] == ["kid1"]


def test_nothing_to_stop_is_still_a_409(client):
    tc, _ = client
    r = tc.post("/api/v1/chats/nobody/supervisor/children/stop")
    assert r.status_code == 409 and "nothing to stop" in r.json()["detail"]
    assert sup._control_id(" nobody ") == "nobody"
