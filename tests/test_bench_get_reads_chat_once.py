"""GET /bench reads the conversation's chat record once.

It read it three times: for the conversation layer's placements
(``load_layers``), for ``loadedMcp`` (``mcp_ondemand.read_record``) and for
the conversation lens (``conversation_known``).  Each read decrypts and
validates the whole record; measured 2026-12-25 on a 24 MB conversation, the
GET took 0.46 s against 0.21 s with no conversation, on an idle server.  The
Bench shows "Loading..." until this GET returns.

The three answers must still come out of the one read, so each is asserted
alongside the count.
"""
from __future__ import annotations

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.api import bench as bench_api
from app.models.activation import ItemSpec
from app.models.chat import Chat
from app.services import bench as svc
from app.utils import mcp_ondemand

PID = "proj1"
CID = "chat1"


def _items():
    return [
        svc.BenchItem(ItemSpec(key="skill:pick", kind="skill"), "pick", "user", tokens=50),
        svc.BenchItem(ItemSpec(key="mcp:jira", kind="mcp"), "jira", "user", tokens=41000,
                      health={"enabled": True}),
    ]


class _CountingChats:
    def __init__(self):
        chat = Chat(id=CID, title="t", createdAt=1, lastActiveAt=1)
        chat.placements = {"skill:pick": "always", "mcp:jira": "ondemand"}
        chat.loadedMcp = {"jira": ["search"]}
        self.chats = {CID: chat}
        self.reads = []

    def get(self, cid):
        self.reads.append(cid)
        return self.chats.get(cid)


@pytest.fixture
def client(tmp_path, monkeypatch):
    monkeypatch.setenv("ZIYA_HOME", str(tmp_path))
    monkeypatch.setattr(svc, "collect_items", lambda pid: _items())
    chats = _CountingChats()
    # Both seams the three reads went through.
    monkeypatch.setattr(svc, "_chat_storage", lambda pid: chats)
    monkeypatch.setattr(mcp_ondemand, "_chat_storage", lambda pid: chats)
    app = FastAPI()
    app.include_router(bench_api.router)
    c = TestClient(app)
    c.chats = chats
    return c


def _get(c, cid=None):
    q = f"?conversation_id={cid}" if cid else ""
    r = c.get(f"/api/v1/projects/{PID}/bench{q}")
    assert r.status_code == 200, r.text
    return r.json()


def _item(body, key):
    return next(i for i in body["items"] if i["key"] == key)


def test_known_conversation_is_read_once_and_all_three_answers_hold(client):
    body = _get(client, CID)
    assert client.chats.reads == [CID], f"chat record read {len(client.chats.reads)} times"
    # 1. the conversation layer's placements
    assert _item(body, "skill:pick")["effective"] == "always"
    assert _item(body, "skill:pick")["placements"]["conversation"] == "always"
    # 2. loadedMcp for a within-reach server
    assert _item(body, "mcp:jira")["effective"] == "ondemand"
    assert _item(body, "mcp:jira")["loaded"] == ["search"]
    # 3. the conversation lens
    assert "conversation" in body["lenses"]


def test_unknown_conversation_is_read_once_and_offers_no_conversation_lens(client):
    body = _get(client, "no-such-chat")
    assert client.chats.reads == ["no-such-chat"]
    assert "conversation" not in body["lenses"]
    assert _item(body, "skill:pick")["effective"] == "off"
    assert _item(body, "mcp:jira").get("loaded") is None


def test_no_conversation_reads_no_record(client):
    body = _get(client)
    assert client.chats.reads == []
    assert body["lenses"] == ["project", "user"]


def test_callers_that_do_not_pass_the_record_still_read_it(client):
    """``resolve_bench`` is the prompt builder's seam too; without ``chat``
    it must read the conversation layer itself, as before."""
    result = svc.resolve_bench(PID, CID, _items())
    assert client.chats.reads == [CID]
    assert "skill:pick" in result.always_set()
