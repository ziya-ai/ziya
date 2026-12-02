"""
``spawnedBy`` reaches the sidebar and survives a browser push.

The sidebar marks a chat_spawn child with its own glyph.  It renders from
ChatSummary, so the field must be built into every summary; and bulk-sync
takes the client's record wholesale, so a push that omits the field must
not erase it (it also drives the spawn depth limit).

These FAIL against the unpatched tree: ChatSummary has no ``spawnedBy``
and bulk-sync drops an omitted extra.
"""
import json
import os
import time
from unittest.mock import patch

import pytest
from fastapi.testclient import TestClient

from app.models.chat import Chat
from app.storage.chats import ChatStorage


def _record(chat_id, **extra):
    now = int(time.time() * 1000)
    rec = {"id": chat_id, "title": chat_id, "messages": [],
           "createdAt": now, "lastActiveAt": now, "_version": now}
    rec.update(extra)
    return rec


@pytest.fixture
def storage(tmp_path):
    proj = tmp_path / "proj"
    (proj / "chats").mkdir(parents=True)
    return ChatStorage(proj)


def _summaries(storage):
    return {s.id: s for s in storage.list_summaries()}


def test_built_spawn_children_are_marked_in_the_listing(storage):
    """Both kinds chat_spawn builds, through the real builders."""
    from app.utils.chat_spawn import build_fork_child, build_handoff_child
    parent = _record("parent", messages=[
        {"id": "m1", "role": "human", "content": "q"},
        {"id": "m2", "role": "assistant", "content": "a"}])
    item = {"title": "child", "instruction": "do it", "model": None}
    now = int(time.time() * 1000)
    fork = build_fork_child(parent, "proj", item, [], now)
    hand = build_handoff_child(parent, "proj", item, [], "# doc", now)
    for rec in (parent, fork, hand):
        storage._write_json(storage._chat_file(rec["id"]), rec)

    s = _summaries(storage)
    assert s[fork["id"]].lineageKind == "fork"
    assert s[hand["id"]].lineageKind == "handoff"
    assert s[fork["id"]].spawnedBy == "parent"
    assert s[hand["id"]].spawnedBy == "parent"
    assert s["parent"].spawnedBy is None


def test_hand_made_children_are_not_marked(storage):
    storage._write_json(storage._chat_file("f"),
                        _record("f", branchedFrom="p", lineageKind="fork"))
    storage._write_json(storage._chat_file("h"),
                        _record("h", branchedFrom="p", lineageKind="handoff"))
    storage._write_json(storage._chat_file("bad"), _record("bad", spawnedBy=7))
    s = _summaries(storage)
    assert s["f"].lineageKind == "fork" and s["f"].spawnedBy is None
    assert s["h"].lineageKind == "handoff" and s["h"].spawnedBy is None
    assert s["bad"].spawnedBy is None   # malformed value does not break the listing


def test_chat_to_summary_carries_spawned_by():
    from app.api.chats import _chat_to_summary
    now = int(time.time() * 1000)
    spawned = Chat(id="c", title="t", createdAt=now, lastActiveAt=now,
                   branchedFrom="p", lineageKind="handoff", spawnedBy="p")
    plain = Chat(id="d", title="t", createdAt=now, lastActiveAt=now)
    assert _chat_to_summary(spawned).spawnedBy == "p"
    assert _chat_to_summary(plain).spawnedBy is None


@pytest.fixture
def client(tmp_path):
    home = tmp_path / ".ziya"
    pid = "proj-spawn"
    proj = home / "projects" / pid
    (proj / "chats").mkdir(parents=True)
    (proj / "project.json").write_text(json.dumps({
        "id": pid, "name": "P", "path": "/x",
        "settings": {"defaultContextIds": [], "defaultSkillIds": []},
        "createdAt": 1, "lastAccessedAt": 1,
    }))
    with patch.dict(os.environ, {"ZIYA_HOME": str(home)}):
        with patch("app.api.chats.get_ziya_home", return_value=home), \
             patch("app.api.chats.get_project_dir", return_value=proj):
            from fastapi import FastAPI
            from app.api.chats import router
            app = FastAPI()
            app.include_router(router)
            yield TestClient(app), pid, proj


def _push(tc, pid, proj, chat):
    r = tc.post(f"/api/v1/projects/{pid}/chats/bulk-sync", json={"chats": [chat]})
    assert r.status_code == 200
    return json.loads((proj / "chats" / f"{chat['id']}.json").read_text())


def test_bulk_sync_keeps_on_disk_spawned_by_and_refuses_a_forged_one(client):
    tc, pid, proj = client
    v0 = int(time.time() * 1000)
    for cid, extra in (("kid", {"spawnedBy": "parent"}), ("plain", {})):
        (proj / "chats" / f"{cid}.json").write_text(json.dumps(
            {"id": cid, "title": cid, "messages": [], "createdAt": v0,
             "lastActiveAt": v0, "_version": v0, **extra}))
    msg = [{"id": "m1", "role": "human", "content": "hi", "timestamp": v0 + 10}]
    newer = {"createdAt": v0, "lastActiveAt": v0 + 10, "_version": v0 + 10, "messages": msg}

    kept = _push(tc, pid, proj, {"id": "kid", "title": "kid", **newer})
    assert len(kept["messages"]) == 1, "the newer push was accepted"
    assert kept["spawnedBy"] == "parent"

    forged = _push(tc, pid, proj, {"id": "plain", "title": "plain", "spawnedBy": "x", **newer})
    assert len(forged["messages"]) == 1
    assert forged.get("spawnedBy") is None
