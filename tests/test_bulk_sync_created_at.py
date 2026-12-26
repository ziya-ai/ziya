"""bulk-sync never moves a chat's createdAt later.

Found 2026-12-24: record 7567c7bd had createdAt equal to the time of its
last message, 40 minutes after its first.  A browser record with no
createdAt is pushed with its last-accessed time in that field
(frontend conversationToServerChat), and the update branch took the push
wholesale.  Runs through the real route.
"""

import json
import os
from contextlib import contextmanager
from pathlib import Path
from unittest.mock import patch

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

PID = "proj-created"


@pytest.fixture
def home(tmp_path):
    h = tmp_path / ".ziya"
    pdir = h / "projects" / PID
    (pdir / "chats").mkdir(parents=True)
    (pdir / "project.json").write_text(json.dumps({
        "id": PID, "name": PID, "path": f"/tmp/{PID}",
        "createdAt": 1, "lastAccessedAt": 1,
    }))
    return h


@contextmanager
def _client(home: Path):
    with patch.dict(os.environ, {"ZIYA_HOME": str(home)}), \
         patch("app.api.chats.get_ziya_home", return_value=home), \
         patch("app.api.chats.get_project_dir",
               side_effect=lambda pid: home / "projects" / pid):
        from app.api.chats import router
        app = FastAPI()
        app.include_router(router)
        yield TestClient(app)


def _storage(home: Path):
    from app.storage.chats import ChatStorage
    return ChatStorage(home / "projects" / PID)


def _seed(home: Path, created: int, ver: int) -> None:
    st = _storage(home)
    st._write_json(st._chat_file("c1"), {
        "id": "c1", "title": "a real title", "projectId": PID,
        "messages": [{"id": "m1", "role": "human", "content": "q", "timestamp": 1}],
        "createdAt": created, "lastActiveAt": ver, "_version": ver,
    })


def _push(client, created: int, ver: int, extra_msg: bool = True):
    msgs = [{"id": "m1", "role": "human", "content": "q", "timestamp": 1}]
    if extra_msg:
        msgs.append({"id": "m2", "role": "assistant", "content": "a", "timestamp": 2})
    r = client.post(f"/api/v1/projects/{PID}/chats/bulk-sync", json={"chats": [{
        "id": "c1", "title": "a real title", "projectId": PID, "groupId": None,
        "contextIds": [], "skillIds": [], "additionalFiles": [],
        "messages": msgs, "createdAt": created, "lastActiveAt": ver, "_version": ver,
    }]})
    assert r.status_code == 200, r.text
    return r.json()


def _record(home: Path) -> dict:
    st = _storage(home)
    return st._read_json(st._chat_file("c1"))


def test_later_created_at_in_a_push_is_not_taken(home):
    _seed(home, created=1000, ver=5000)
    with _client(home) as c:
        out = _push(c, created=9000, ver=9000)
    rec = _record(home)
    # Positive: the push was applied (its message is on the record).
    assert out["updated"] == 1
    assert [m["id"] for m in rec["messages"]] == ["m1", "m2"]
    assert rec["createdAt"] == 1000


def test_earlier_created_at_in_a_push_is_taken(home):
    # The record's own value may be a drifted one; the earlier is right.
    _seed(home, created=9000, ver=5000)
    with _client(home) as c:
        _push(c, created=1000, ver=9500)
    assert _record(home)["createdAt"] == 1000


def test_unknown_created_at_on_disk_takes_the_push(home):
    _seed(home, created=0, ver=5000)
    with _client(home) as c:
        _push(c, created=4000, ver=9000)
    assert _record(home)["createdAt"] == 4000
