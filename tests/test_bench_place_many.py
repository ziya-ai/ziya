"""
PUT /bench/place-many: a package row moved on the board is one request.

Reported 2026-12-26: moving a 28-skill package between lanes placed its
items one request at a time (about 15 s apart in the browser, with nothing
on screen saying a move was running).  Each request rewrote the layer's
document (for the conversation layer, the whole chat record) and made every
other bench view refetch.  The bulk route validates every placement, writes
once and answers with one view.
"""
from __future__ import annotations

import pytest

from app.api import bench as bench_api
from app.services import bench as svc
from app.storage.json_state import JsonStateStore
from tests.test_bench_api import CID, PID, _get, _item, client  # noqa: F401 -- fixture


def _put_many(c, moves, layer, cid=None):
    return c.put(f"/api/v1/projects/{PID}/bench/place-many",
                 json={"moves": [{"key": k, "state": s} for k, s in moves],
                       "layer": layer, "conversation_id": cid})


@pytest.fixture
def writes(monkeypatch):
    """Paths JsonStateStore.write was called with."""
    seen = []
    real = JsonStateStore.write

    def write(self, data):
        seen.append(self.path.name)
        return real(self, data)
    monkeypatch.setattr(JsonStateStore, "write", write)
    return seen


@pytest.mark.parametrize("layer", ["user", "project"])
def test_every_move_lands_in_one_write(client, writes, layer):
    r = _put_many(client, [("skill:disc", "off"), ("skill:pick", "ondemand")], layer)
    assert r.status_code == 200, r.text
    assert writes == ["bench_placements.json"], "one write for the whole package"
    body = r.json()
    assert _item(body, "skill:disc")["placements"][layer] == "off"
    assert _item(body, "skill:pick")["placements"][layer] == "ondemand"
    assert body["deltas"][layer] == 2
    # What a later GET reads is what the PUT answered.
    again = _get(client)
    assert _item(again, "skill:disc")["effective"] == "off"
    assert _item(again, "skill:pick")["effective"] == "ondemand"


def test_conversation_layer_updates_the_chat_record_once(client, monkeypatch):
    calls = []
    real = client.chats.update

    def update(cid, data):
        calls.append(cid)
        return real(cid, data)
    monkeypatch.setattr(client.chats, "update", update)
    r = _put_many(client, [("skill:disc", "always"), ("skill:pick", "always")], "conversation", cid=CID)
    assert r.status_code == 200, r.text
    assert calls == [CID]
    assert client.chats.get(CID).placements == {"skill:disc": "always", "skill:pick": "always"}
    assert r.json()["weight"]["always"] == 41000 + 100 + 50


def test_shelved_to_on_hand_as_a_package(client):
    """The reported gesture: a package that is shelved, put on hand."""
    assert _put_many(client, [("skill:disc", "off"), ("skill:pick", "off")], "project").status_code == 200
    r = _put_many(client, [("skill:disc", "always"), ("skill:pick", "always")], "project")
    assert r.status_code == 200, r.text
    assert sorted(svc.always_skill_names(PID, None)) == ["disc", "pick"]


def test_one_rejected_move_stores_nothing(client, writes):
    r = _put_many(client, [("skill:disc", "off"), ("skill:ghost", "off")], "project")
    assert r.status_code == 409
    assert r.json()["detail"]["reason"] == "unknown_key" and r.json()["detail"]["key"] == "skill:ghost"
    assert writes == []
    assert _item(_get(client), "skill:disc")["placements"]["project"] is None
    # Positive control: the same first move alone is accepted.
    assert _put_many(client, [("skill:disc", "off")], "project").status_code == 200


def test_null_clears_within_the_same_call(client):
    _put_many(client, [("skill:disc", "off"), ("skill:pick", "always")], "project")
    r = _put_many(client, [("skill:disc", None), ("skill:pick", "off")], "project")
    body = r.json()
    assert _item(body, "skill:disc")["placements"]["project"] is None
    assert _item(body, "skill:disc")["effective"] == "ondemand"
    assert _item(body, "skill:pick")["placements"]["project"] == "off"
    assert body["deltas"]["project"] == 1


def test_meta_names_the_writer_for_each_key(client):
    _put_many(client, [("skill:disc", "off"), ("skill:pick", "off")], "project")
    meta = svc.placement_meta(PID)["project"]
    assert set(meta) == {"skill:disc", "skill:pick"}
    assert {m["via"] for m in meta.values()} == {"hub"}


def test_user_layer_mcp_moves_sync_the_enable_switch(client):
    r = _put_many(client, [("mcp:jira", "off"), ("skill:disc", "off")], "user")
    assert r.status_code == 200, r.text
    assert client.mcp_calls == [("jira", False)]
    # The project layer never touches it.
    _put_many(client, [("mcp:jira", "ondemand")], "project")
    assert client.mcp_calls == [("jira", False)]


def test_conversation_layer_needs_a_known_conversation(client):
    moves = [("skill:disc", "always")]
    assert _put_many(client, moves, "conversation").status_code == 400
    assert _put_many(client, moves, "conversation", cid="nope").status_code == 404


def test_no_moves_is_accepted_and_writes_nothing(client, writes):
    r = _put_many(client, [], "project")
    assert r.status_code == 200, r.text
    assert writes == [] and r.json()["deltas"]["project"] == 0


def test_single_place_still_goes_through_the_same_writer(client, writes):
    r = client.put(f"/api/v1/projects/{PID}/bench/place",
                   json={"key": "skill:disc", "layer": "project", "state": "always"})
    assert r.status_code == 200, r.text
    assert writes == ["bench_placements.json"]
    assert _item(r.json(), "skill:disc")["effective"] == "always"


def test_route_is_registered_and_cannot_be_captured():
    paths = {(r.path, tuple(sorted(r.methods))) for r in bench_api.router.routes}
    assert ("/api/v1/projects/{project_id}/bench/place-many", ("PUT",)) in paths
