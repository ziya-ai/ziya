"""``GET /api/v1/supervisor/paused``: the conversations this server holds
paused, for the sidebar (reported 2026-12-20: nothing on a row or in its
menu said that its children were paused).

Asserted through the route, after a real pause through the pause route.
"""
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
    for cid, parent in (("P", None), ("kid", "P"), ("other", None)):
        rec = {"id": cid, "title": cid, "createdAt": 1, "lastActiveAt": 9_000_000_000_000,
               "messages": []}
        if parent:
            rec["spawnedBy"] = parent
        (chats / f"{cid}.json").write_text(json.dumps(rec))
    monkeypatch.setenv("ZIYA_HOME", str(home))
    from app.storage import chat_index
    chat_index.invalidate()
    sj._reset_for_tests()
    sup._roots.clear()
    chat_spawn._reset_for_tests()
    monkeypatch.setattr(sup, "ensure_loop", lambda: None)
    monkeypatch.setattr(sup, "request_pass", lambda: None)
    running = ["kid", "other"]

    async def cancel(conversation_id, reason):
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
    yield TestClient(app)
    sup._roots.clear()
    sj._reset_for_tests()
    chat_spawn._reset_for_tests()
    chat_index.invalidate()


def test_paused_ids_follow_pause_and_resume(env):
    tc = env
    assert tc.get("/api/v1/supervisor/paused").json() == {"paused": []}
    assert tc.post("/api/v1/chats/P/supervisor/children/pause").status_code == 200
    assert tc.get("/api/v1/supervisor/paused").json() == {"paused": ["kid"]}   # not "other"
    assert tc.post("/api/v1/chats/P/supervisor/children/resume").status_code == 200
    assert tc.get("/api/v1/supervisor/paused").json() == {"paused": []}


def test_a_paused_child_of_a_join_and_a_held_queued_child_are_listed():
    from collections import OrderedDict
    sj._reset_for_tests()
    sup._roots.clear()
    chat_spawn._reset_for_tests()
    try:
        sj._joins["P"] = sj._Join("P", OrderedDict(
            a=sj._Child(title="a", paused=True), b=sj._Child(title="b"),
            c=sj._Child(title="c", paused=True, failed=True)), root_id="P")
        chat_spawn._queue["q"] = {"root": "P", "parent": "P", "start": None}
        chat_spawn.hold(["q", "not-queued"])
        assert sup.paused_ids() == ["a", "q"]
    finally:
        sj._reset_for_tests()
        chat_spawn._reset_for_tests()
