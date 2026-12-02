"""HTTP surface for per-block operator controls.

    GET    /task-runs/{id}/block-controls
    POST   /task-runs/{id}/blocks/{block_id}/control   {action}
    DELETE /task-runs/{id}/blocks/{block_id}/control

What a control DOES is covered end to end in tests/test_block_controls.py;
here: the endpoints write the file the executor reads, and refuse the
requests that could not mean anything.
"""

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.models.project import ProjectCreate
from app.models.task_run import TaskRunBlockState, TaskRunCreate
from app.storage.projects import ProjectStorage
from app.storage.task_runs import TaskRunStorage
from app.utils import block_controls as bc

SNAPSHOT = {
    "id": "root", "block_type": "group", "body": [
        {"id": "t1", "block_type": "task", "name": "inventory"},
        {"id": "gate", "block_type": "ask", "name": "sign-off"},
        {"id": "loop", "block_type": "repeat", "name": "migrate",
         "repeat_mode": "count", "repeat_count": 3, "body": [
             {"id": "t2", "block_type": "task", "name": "one file"},
         ]},
        {"id": "c1", "block_type": "call", "call_target": "other"},
    ],
}
CALL_SNAPSHOTS = {
    "c1": {"root": {"id": "callee-root", "block_type": "group", "body": [
        {"id": "ct", "block_type": "task", "name": "callee task"},
    ]}},
}


@pytest.fixture
def tmp_ziya_home(tmp_path, monkeypatch):
    monkeypatch.setenv("ZIYA_HOME", str(tmp_path))
    return tmp_path


@pytest.fixture
def project_id(tmp_ziya_home):
    storage = ProjectStorage(tmp_ziya_home)
    return storage.create(
        ProjectCreate(name="p", path=str(tmp_ziya_home))).id


@pytest.fixture
def run_storage(tmp_ziya_home, project_id):
    from app.utils.paths import get_project_dir
    return TaskRunStorage(get_project_dir(project_id))


@pytest.fixture
def client(tmp_ziya_home):
    from app.api.task_runs import router
    app = FastAPI()
    app.include_router(router)
    return TestClient(app)


@pytest.fixture
def live_run(run_storage):
    """A running run with a live executor (the lock is what the endpoint
    consults), a snapshot, and per-block state."""
    run = run_storage.create(TaskRunCreate(card_id="card-1"))
    run_storage.set_card_snapshot(run.id, SNAPSHOT)
    for bid, btype in (("root", "group"), ("t1", "task"), ("gate", "ask"),
                       ("loop", "repeat"), ("c1", "call")):
        run_storage.set_block_state(run.id, TaskRunBlockState(
            block_id=bid, block_type=btype))
    run_storage.update_status(run.id, "running")
    run_storage.mark_active(run.id)
    yield run_storage.get(run.id)
    run_storage.mark_inactive(run.id)


def _url(project_id, run_id, block_id=None):
    base = f"/api/v1/projects/{project_id}/task-runs/{run_id}"
    return f"{base}/block-controls" if block_id is None \
        else f"{base}/blocks/{block_id}/control"


class TestSetAndClear:
    @pytest.mark.parametrize("action", ["pause", "skip", "bypass"])
    def test_set_writes_what_the_executor_reads(
            self, client, project_id, run_storage, live_run, action):
        res = client.post(_url(project_id, live_run.id, "loop"),
                          json={"action": action})
        assert res.status_code == 200, res.text
        assert res.json()["controls"]["loop"]["action"] == action
        # The seam: the executor reads this file through block_controls.
        on_disk = bc.read_controls(run_storage.runs_dir, live_run.id)
        assert on_disk["loop"]["action"] == action

    def test_get_and_delete(self, client, project_id, run_storage, live_run):
        assert client.get(_url(project_id, live_run.id)).json()["controls"] == {}
        client.post(_url(project_id, live_run.id, "t1"), json={"action": "pause"})
        got = client.get(_url(project_id, live_run.id)).json()
        assert list(got["controls"]) == ["t1"]
        res = client.delete(_url(project_id, live_run.id, "t1"))
        assert res.status_code == 200 and res.json()["controls"] == {}
        assert bc.read_controls(run_storage.runs_dir, live_run.id) == {}

    def test_block_inside_a_loop_body_is_addressable(
            self, client, project_id, live_run):
        res = client.post(_url(project_id, live_run.id, "t2"),
                          json={"action": "bypass"})
        assert res.status_code == 200, res.text

    def test_block_of_a_called_card_is_addressable(
            self, client, project_id, run_storage, live_run):
        run = run_storage.get(live_run.id)
        run.call_snapshots = CALL_SNAPSHOTS
        run_storage._write_json(run_storage._run_file(run.id), run.model_dump())
        res = client.post(_url(project_id, live_run.id, "ct"),
                          json={"action": "skip"})
        assert res.status_code == 200, res.text


class TestRefusals:
    def test_unknown_run_404(self, client, project_id):
        assert client.get(_url(project_id, "nope")).status_code == 404
        assert client.post(_url(project_id, "nope", "t1"),
                           json={"action": "pause"}).status_code == 404

    def test_unknown_action_422(self, client, project_id, run_storage, live_run):
        res = client.post(_url(project_id, live_run.id, "t1"),
                          json={"action": "explode"})
        assert res.status_code == 422
        assert bc.read_controls(run_storage.runs_dir, live_run.id) == {}

    def test_block_not_in_the_run_404(self, client, project_id, live_run):
        res = client.post(_url(project_id, live_run.id, "ghost"),
                          json={"action": "pause"})
        assert res.status_code == 404

    def test_terminal_run_409(self, client, project_id, run_storage, live_run):
        run_storage.update_status(live_run.id, "done")
        res = client.post(_url(project_id, live_run.id, "t1"),
                          json={"action": "pause"})
        assert res.status_code == 409

    def test_no_live_executor_409(self, client, project_id, run_storage, live_run):
        run_storage.mark_inactive(live_run.id)
        res = client.post(_url(project_id, live_run.id, "t1"),
                          json={"action": "pause"})
        assert res.status_code == 409
        assert bc.read_controls(run_storage.runs_dir, live_run.id) == {}

    def test_finished_block_409(self, client, project_id, run_storage, live_run):
        run_storage.update_block_status(live_run.id, "t1", "done")
        res = client.post(_url(project_id, live_run.id, "t1"),
                          json={"action": "skip"})
        assert res.status_code == 409

    @pytest.mark.parametrize("action", ["skip", "bypass"])
    def test_ask_block_cannot_be_skipped(
            self, client, project_id, live_run, action):
        res = client.post(_url(project_id, live_run.id, "gate"),
                          json={"action": action})
        assert res.status_code == 422

    def test_ask_block_can_be_paused(self, client, project_id, live_run):
        res = client.post(_url(project_id, live_run.id, "gate"),
                          json={"action": "pause"})
        assert res.status_code == 200, res.text
