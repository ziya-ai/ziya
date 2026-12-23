"""A run listing returns heads, not whole run records.

Page-death reports of 2026-12-16 (three) and 2026-12-21: a tab went from
under 400 MB to 3-4 GB of heap in about two minutes, with one chat stream
attached, zero streamed text and two mounted run streams holding no events.
The Task Cards deck fetched ``GET /task-runs`` on open and every 4 s while a
run was live: every run record of the project in full (block states,
iteration summaries, artifacts).  Measured on one project: 55 MB of JSON for
178 runs, about 180 MB of heap per response.  From that list the deck reads
id, card, status, times, attempt and conversation id.

``TaskRunStorage.list_heads`` returns those scalar fields, read once per
file; ``GET /task-runs?summary=true`` serves them.  The default response is
unchanged.
"""
import json
import os
import time
from unittest.mock import patch

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.models.task_card import Artifact
from app.models.task_run import TaskRunBlockState, TaskRunCreate
from app.storage.task_runs import TaskRunStorage

HEAVY = 200_000          # characters per artifact summary


@pytest.fixture
def ziya_home(tmp_path):
    home = tmp_path / ".ziya"
    home.mkdir()
    return home


@pytest.fixture
def project_dir(ziya_home):
    project_id = "test-project-heads"
    proj = ziya_home / "projects" / project_id
    proj.mkdir(parents=True)
    (proj / "project.json").write_text(json.dumps({
        "id": project_id,
        "name": "Test",
        "path": "/tmp/x",
        "settings": {"defaultContextIds": [], "defaultSkillIds": []},
        "createdAt": int(time.time() * 1000),
        "lastAccessedAt": int(time.time() * 1000),
    }))
    return project_id


@pytest.fixture
def client(ziya_home, project_dir):
    with patch.dict(os.environ, {"ZIYA_HOME": str(ziya_home)}), \
         patch("app.api.task_runs.get_ziya_home", return_value=ziya_home), \
         patch("app.api.task_runs.get_project_dir",
               return_value=ziya_home / "projects" / project_dir):
        from app.api.task_runs import router

        app = FastAPI()
        app.include_router(router)
        yield TestClient(app), project_dir, ziya_home


@pytest.fixture
def storage(client):
    _, pid, home = client
    return TaskRunStorage(home / "projects" / pid)


def _heavy_run(storage, card_id, conversation=None):
    """A run record with a block artifact and a run artifact, as a finished
    run has."""
    run = storage.create(TaskRunCreate(card_id=card_id, source_conversation_id=conversation))
    storage.set_block_state(run.id, TaskRunBlockState(
        block_id="b1", block_type="task", artifact=Artifact(summary="x" * HEAVY)))
    storage.set_artifact(run.id, Artifact(summary="y" * HEAVY))
    time.sleep(0.005)    # distinct created_at, so "newest first" is defined
    return run.id


def _ids(rows):
    return [r["id"] for r in rows]


# -- storage ---------------------------------------------------------------

def test_heads_list_every_run_with_the_fields_a_listing_reads(storage):
    a = _heavy_run(storage, "card-a", "conv-1")
    _heavy_run(storage, "card-b")
    _heavy_run(storage, "card-a")
    full = storage.list()
    heads = storage.list_heads()
    assert len(heads) == 3
    assert _ids(heads) == [r.id for r in full]          # same runs, newest first
    by_id = {h["id"]: h for h in heads}
    assert by_id[a]["card_id"] == "card-a"
    assert by_id[a]["source_conversation_id"] == "conv-1"
    for h in heads:
        for field in ("id", "card_id", "status", "created_at", "updated_at", "attempt"):
            assert field in h, field
        assert not any(isinstance(v, (dict, list)) for v in h.values())
    full_size = len(json.dumps([r.model_dump() for r in full], default=str))
    assert full_size > 3 * 2 * HEAVY                    # the fixture is heavy
    assert len(json.dumps(heads)) < full_size / 100


def test_heads_honour_the_card_filter(storage):
    a = _heavy_run(storage, "card-a")
    _heavy_run(storage, "card-b")
    c = _heavy_run(storage, "card-a")
    assert set(_ids(storage.list_heads(card_id="card-a"))) == {a, c}
    assert storage.list_heads(card_id="card-none") == []
    assert len(storage.list_heads()) == 3


def test_a_record_is_read_again_only_when_it_changes(storage, monkeypatch):
    a = _heavy_run(storage, "card-a")
    b = _heavy_run(storage, "card-b")
    reads = []
    real = storage._read_json

    def counting(path):
        reads.append(str(path))
        return real(path)

    monkeypatch.setattr(storage, "_read_json", counting)
    assert len(storage.list_heads()) == 2
    assert len(reads) == 2                              # the scan did read
    reads.clear()
    assert len(storage.list_heads()) == 2
    assert reads == []                                  # nothing changed: nothing read

    storage.update_status(a, "running")
    reads.clear()                                       # update_status reads too
    heads = {h["id"]: h for h in storage.list_heads()}
    assert len(reads) == 1 and a in reads[0]            # only the changed record
    assert heads[a]["status"] == "running"
    assert heads[b]["status"] == "queued"


def test_a_deleted_run_leaves_the_listing(storage):
    a = _heavy_run(storage, "card-a")
    b = _heavy_run(storage, "card-b")
    assert set(_ids(storage.list_heads())) == {a, b}
    os.remove(storage._run_file(a))
    assert _ids(storage.list_heads()) == [b]
    assert not any(a in key for key in TaskRunStorage._summary_cache)


# -- the route the deck calls ----------------------------------------------

def test_summary_listing_over_the_api_carries_no_bodies(client, storage):
    c, pid, _ = client
    _heavy_run(storage, "card-a", "conv-1")
    _heavy_run(storage, "card-b")
    url = f"/api/v1/projects/{pid}/task-runs"

    full = c.get(url)
    assert full.status_code == 200, full.text
    full_rows = full.json()
    # The default is unchanged: whole records.
    assert len(full_rows) == 2
    assert all(r["block_states"] and r["artifact"] for r in full_rows)

    slim = c.get(url, params={"summary": "true"})
    assert slim.status_code == 200, slim.text
    rows = slim.json()
    assert _ids(rows) == _ids(full_rows)
    for key in ("status", "card_id", "created_at", "attempt", "source_conversation_id"):
        assert [r[key] for r in rows] == [r[key] for r in full_rows], key
    assert all(r["block_states"] == {} and r["artifact"] is None for r in rows)
    assert len(slim.content) < len(full.content) / 50


def test_summary_listing_over_the_api_honours_the_card_filter(client, storage):
    c, pid, _ = client
    a = _heavy_run(storage, "card-a")
    _heavy_run(storage, "card-b")
    rows = c.get(f"/api/v1/projects/{pid}/task-runs",
                 params={"summary": "true", "card_id": "card-a"}).json()
    assert _ids(rows) == [a]
    assert rows[0]["block_states"] == {}
