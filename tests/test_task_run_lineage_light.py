"""A run's lineage is found from run heads, and a run record has a validator.

The run tile asks for its lineage (the attempt rail) on mount and on every
status change, and polls its run every 15 s while it is live.

* ``list_lineage`` used ``list()``, which reads and validates every run of
  the project: 2.3 s for a two-attempt lineage in a project with 365 runs,
  and 9.4 MB of response for a rail that shows status, attempt and progress.
  It now reads the members' records only, and ``light`` drops their
  artifacts and snapshots.
* ``GET /task-runs/{id}`` carries an ETag and answers 304 to a matching
  ``If-None-Match``, so a poll of a record that has not changed sends no body.
"""
import json
import os
import time
from unittest.mock import patch

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.models.task_card import Artifact
from app.models.task_run import IterationSummary, TaskRunBlockState, TaskRunCreate
from app.storage.task_runs import TaskRunStorage

HEAVY = 200_000


@pytest.fixture
def ziya_home(tmp_path):
    home = tmp_path / ".ziya"
    home.mkdir()
    return home


@pytest.fixture
def project_dir(ziya_home):
    project_id = "test-project-lineage"
    proj = ziya_home / "projects" / project_id
    proj.mkdir(parents=True)
    (proj / "project.json").write_text(json.dumps({
        "id": project_id, "name": "Test", "path": "/tmp/x",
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


def _heavy(storage, run_id):
    storage.set_block_state(run_id, TaskRunBlockState(
        block_id="loop", block_type="repeat", status="done",
        artifact=Artifact(summary="x" * HEAVY)))
    storage.append_iteration_summary(run_id, "loop", IterationSummary(index=0, status="passed"))
    storage.set_artifact(run_id, Artifact(summary="y" * HEAVY))
    time.sleep(0.005)


@pytest.fixture
def lineage(storage):
    """Two attempts of one card and an unrelated run, all heavy."""
    first = storage.create(TaskRunCreate(card_id="card-a"))
    _heavy(storage, first.id)
    second = storage.create(TaskRunCreate(
        card_id="card-a", parent_run_id=first.id, root_run_id=first.id,
        attempt=2, resume_kind="retry_from"))
    _heavy(storage, second.id)
    other = storage.create(TaskRunCreate(card_id="card-b"))
    _heavy(storage, other.id)
    return first.id, second.id, other.id


def _count_reads(monkeypatch):
    reads = []
    real = TaskRunStorage._read_json

    def counting(self, path):
        reads.append(str(path))
        return real(self, path)

    monkeypatch.setattr(TaskRunStorage, "_read_json", counting)
    return reads


# -- storage ---------------------------------------------------------------

def test_lineage_holds_its_attempts_in_order_and_nothing_else(storage, lineage):
    first, second, other = lineage
    runs = storage.list_lineage(first)
    assert [r.id for r in runs] == [first, second]
    assert [r.attempt for r in runs] == [1, 2]
    assert all(r.artifact is not None for r in runs)          # default: whole records
    assert [r.id for r in storage.list_lineage(other)] == [other]
    assert storage.lineage_root(second) == first
    assert storage.lineage_root(other) == other
    assert storage.lineage_root("no-such-run") is None


def test_light_lineage_keeps_progress_and_drops_bodies(storage, lineage):
    first, second, _ = lineage
    light = storage.list_lineage(first, light=True)
    assert [r.id for r in light] == [first, second]
    for r in light:
        assert r.artifact is None and r.card_snapshot is None
        state = r.block_states["loop"]
        assert state.status == "done" and state.block_type == "repeat"
        assert state.artifact is None
        assert [s.status for s in state.iteration_summaries] == ["passed"]
    full_size = len(json.dumps([r.model_dump() for r in storage.list_lineage(first)], default=str))
    light_size = len(json.dumps([r.model_dump() for r in light], default=str))
    assert full_size > 2 * 2 * HEAVY and light_size < full_size / 50
    # The stored records are untouched.
    assert storage.get(first).artifact is not None


def test_lineage_reads_only_its_own_records(storage, lineage, monkeypatch):
    first, second, other = lineage
    storage.list_heads()                                      # heads are cached per file
    reads = _count_reads(monkeypatch)
    assert len(storage.list_lineage(first, light=True)) == 2
    assert reads, "the lineage read nothing"
    assert any(first in p for p in reads) and any(second in p for p in reads)
    assert not any(other in p for p in reads), "an unrelated run's record was read"


def test_etag_changes_with_every_write(storage, lineage):
    first, _, _ = lineage
    before = storage.record_etag(first)
    assert before and before == storage.record_etag(first)
    storage.update_status(first, "running")
    assert storage.record_etag(first) != before
    assert storage.record_etag("no-such-run") is None


# -- routes ----------------------------------------------------------------

def test_light_lineage_over_the_api(client, lineage):
    c, pid, _ = client
    first, second, _ = lineage
    url = f"/api/v1/projects/{pid}/task-runs/{second}/lineage"
    full = c.get(url)
    assert full.status_code == 200, full.text
    assert [r["id"] for r in full.json()] == [first, second]
    assert all(r["artifact"] for r in full.json())            # default unchanged

    light = c.get(url, params={"light": "true"})
    assert light.status_code == 200, light.text
    rows = light.json()
    assert [r["id"] for r in rows] == [first, second]
    assert [r["resume_kind"] for r in rows] == ["initial", "retry_from"]
    assert all(r["artifact"] is None for r in rows)
    assert all(r["block_states"]["loop"]["iteration_summaries"][0]["status"] == "passed" for r in rows)
    assert len(light.content) < len(full.content) / 50


def test_lineage_of_an_unknown_run_is_404(client, lineage):
    c, pid, _ = client
    r = c.get(f"/api/v1/projects/{pid}/task-runs/no-such-run/lineage")
    assert r.status_code == 404


def test_an_unchanged_run_answers_304_and_a_changed_one_sends_the_body(client, storage, lineage):
    c, pid, _ = client
    first, _, _ = lineage
    url = f"/api/v1/projects/{pid}/task-runs/{first}"

    full = c.get(url)
    assert full.status_code == 200, full.text
    etag = full.headers.get("etag")
    assert etag and full.json()["id"] == first

    same = c.get(url, headers={"If-None-Match": etag})
    assert same.status_code == 304 and same.content == b""
    assert same.headers.get("etag") == etag

    storage.update_status(first, "running")
    changed = c.get(url, headers={"If-None-Match": etag})
    assert changed.status_code == 200
    assert changed.json()["status"] == "running"
    assert changed.headers.get("etag") not in (None, etag)


def test_an_unknown_run_is_404_with_or_without_a_validator(client):
    c, pid, _ = client
    url = f"/api/v1/projects/{pid}/task-runs/no-such-run"
    assert c.get(url).status_code == 404
    assert c.get(url, headers={"If-None-Match": '"abc"'}).status_code == 404
