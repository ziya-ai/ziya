"""Stop children reaches running children the server knows only from
their records.

Reported 2026-12-08: after a restart, Stop on a parent answered 409
"nothing to stop" while its children ran.  What the supervisor holds is in
memory; a child spawned without ``report``, or resumed after the restart
outside any tree, is in none of it.
"""
import json

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.utils import spawn_join as sj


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
    running = ["kid", "grandkid", "unrelated"]
    cancelled = []

    async def cancel(conversation_id, reason):
        cancelled.append(conversation_id)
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
    sj._reset_for_tests()
    chat_index.invalidate()


def test_running_children_are_stopped_though_no_tree_is_held(env):
    tc, running, cancelled = env
    assert tc.get("/api/v1/chats/P/supervisor/wait").json()["remaining"] == 0   # no join
    r = tc.post("/api/v1/chats/P/supervisor/children/stop")
    assert r.status_code == 200, r.text
    assert r.json()["children"] == ["kid", "grandkid"]
    assert r.json()["stopped"] == ["kid", "grandkid"]
    assert cancelled == ["kid", "grandkid"]          # not the finished child
    assert running == ["unrelated"]                  # nor a conversation outside the tree

    again = tc.post("/api/v1/chats/P/supervisor/children/stop")
    assert again.status_code == 409 and "nothing to stop" in again.json()["detail"]
    assert tc.post("/api/v1/chats/unrelated/supervisor/children/stop").status_code == 409
