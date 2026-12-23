"""
bulk-sync must not restore a conversation's context files from the
browser's mirror.

``additionalFiles`` and its owner tags (``_modelAddedFiles``,
``_autoAddedFiles``, ``_autoTrackedFiles``; ``_inheritedFiles`` was already
guarded) are written only on the server: chat_spawn, context_add_file,
auto_context, the context budget, the selection route.  The browser's
IndexedDB copy is a mirror from its last pull.  The merge took
``additionalFiles`` from the push, so a file a removal or a budget demotion
had taken off the record came back with its owner tag gone, read as a
user file and was never demoted again.  Observed 2026-12-16: a spawned
child carried 75 such files (474k tokens) on every turn while its tree
showed 3 checked.
"""
import json
import os
import time
from unittest.mock import patch

import pytest
from fastapi.testclient import TestClient


@pytest.fixture
def client(tmp_path):
    home = tmp_path / ".ziya"
    pid = "proj-ctxfiles"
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


def _path(proj):
    return proj / "chats" / "c1.json"


def _read(proj):
    return json.loads(_path(proj).read_text())


MIRROR = ["a.md", "b.py", "c.md", "d.py"]


def _seed(tc, pid, proj, v0):
    chat = {"id": "c1", "title": "T", "messages": [], "createdAt": v0,
            "lastActiveAt": v0, "_version": v0}
    assert tc.post(f"/api/v1/projects/{pid}/chats/bulk-sync",
                   json={"chats": [chat]}).status_code == 200
    # The server's writers since the browser's last pull: the child was
    # spawned with four inherited files, then the user removed b.py and
    # c.md (conversation_selection._apply_removed: off the record, tag
    # forgotten), and the model added e.py.
    raw = _read(proj)
    raw["additionalFiles"] = ["a.md", "d.py", "e.py"]
    raw["_inheritedFiles"] = ["a.md", "d.py"]
    raw["_modelAddedFiles"] = ["e.py"]
    raw["_autoAddedFiles"] = []
    raw["_autoTrackedFiles"] = {"big.log": {"tokens": 90000}}
    _path(proj).write_text(json.dumps(raw))


def _push(tc, pid, v, **extra):
    chat = {"id": "c1", "title": "T", "createdAt": v, "lastActiveAt": v, "_version": v,
            "messages": [{"id": "m1", "role": "human", "content": "next turn", "timestamp": v}],
            **extra}
    r = tc.post(f"/api/v1/projects/{pid}/chats/bulk-sync", json={"chats": [chat]})
    assert r.status_code == 200
    return r.json()


def _owner(chat, path):
    from app.utils.context_budget import system_owner
    return system_owner(chat, path) or "user"


def test_stale_mirror_does_not_restore_removed_files(client):
    tc, pid, proj = client
    v0 = int(time.time() * 1000)
    _seed(tc, pid, proj, v0)

    out = _push(tc, pid, v0 + 10, additionalFiles=list(MIRROR), _modelAddedFiles=[])
    assert out["updated"] == 1, "the newer push must actually be applied"

    on_disk = _read(proj)
    assert [m["id"] for m in on_disk["messages"]] == ["m1"], "push content landed"
    assert on_disk["additionalFiles"] == ["a.md", "d.py", "e.py"]
    assert on_disk["_modelAddedFiles"] == ["e.py"]
    assert on_disk["_autoTrackedFiles"] == {"big.log": {"tokens": 90000}}
    # What the budget and the file panel read: no file became a user file.
    assert {p: _owner(on_disk, p) for p in on_disk["additionalFiles"]} == {
        "a.md": "inherited", "d.py": "inherited", "e.py": "model"}


def test_push_omitting_the_fields_keeps_them(client):
    tc, pid, proj = client
    v0 = int(time.time() * 1000)
    _seed(tc, pid, proj, v0)

    _push(tc, pid, v0 + 10)
    on_disk = _read(proj)
    assert on_disk["additionalFiles"] == ["a.md", "d.py", "e.py"]
    assert on_disk["_modelAddedFiles"] == ["e.py"]


def test_new_chat_via_bulk_sync_keeps_its_files(client):
    """A record created by bulk-sync (no record on disk) is taken as sent."""
    tc, pid, proj = client
    v0 = int(time.time() * 1000)
    chat = {"id": "c1", "title": "F", "messages": [], "createdAt": v0,
            "lastActiveAt": v0, "_version": v0, "additionalFiles": ["x.py"]}
    assert tc.post(f"/api/v1/projects/{pid}/chats/bulk-sync",
                   json={"chats": [chat]}).status_code == 200
    assert _read(proj)["additionalFiles"] == ["x.py"]
