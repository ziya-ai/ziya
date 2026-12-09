"""
``list_run_artifacts("self")`` in a run that has no persisted record.

A headless ``ziya task`` run is executed with ``storage=None``, so there
is no run record to read.  Sweep run cli-ab9df4d0d7fc: the triage stage
emitted a valid ``triage_verdicts`` part, the planning stage asked what
the run had emitted, was told "run not found", and refused its commit
plan for a missing artifact that existed.  The current run must be
listable from what its finished tasks emitted in this process.
"""

import sys
import types

import pytest

from app.utils import task_artifacts as ta
from app.utils.task_artifacts import (
    emit_part,
    finish_artifact_collection,
    list_run_artifacts,
    start_artifact_collection,
)

RUN = "cli-0123456789ab"
OTHER = "cli-ba9876543210"


@pytest.fixture(autouse=True)
def _clean_live_index():
    ta._live_parts.clear()
    yield
    ta._live_parts.clear()


@pytest.fixture
def no_run_records(monkeypatch):
    """TaskRunStorage that knows no run, as in a headless CLI run."""
    class FakeStorage:
        def __init__(self, project_dir):
            pass

        def list(self, card_id=None):
            return []

        def get(self, run_id):
            return None

    mod = types.ModuleType("app.storage.task_runs")
    mod.TaskRunStorage = FakeStorage
    monkeypatch.setitem(sys.modules, "app.storage.task_runs", mod)


def _artifacts_dir(tmp_path, run_id):
    d = tmp_path / "project" / "task_runs" / run_id / "artifacts"
    d.mkdir(parents=True, exist_ok=True)
    return str(d)


def _task_emits(tmp_path, run_id, block_id, parts):
    """One task of a run: open a collector, emit, drain (as task_executor does)."""
    token = start_artifact_collection(
        block_id=block_id, artifacts_dir=_artifacts_dir(tmp_path, run_id),
        run_id=run_id,
    )
    try:
        for p in parts:
            ok, msg = emit_part(p)
            assert ok, msg
    finally:
        finish_artifact_collection(token)


def _list_from_later_task(tmp_path, run_id, ref="self"):
    token = start_artifact_collection(
        block_id="planner", artifacts_dir=_artifacts_dir(tmp_path, run_id),
        run_id=run_id,
    )
    try:
        return list_run_artifacts(ref)
    finally:
        finish_artifact_collection(token)


def test_later_task_sees_earlier_tasks_typed_part(tmp_path, no_run_records):
    _task_emits(tmp_path, RUN, "triage", [
        {"part_type": "data", "name": "triage_verdicts",
         "data": {"batch_id": "3850cfae3a", "verdicts": [{"path": "a.py"}]}},
        {"part_type": "text", "name": "notes", "text": "x" * 4000},
    ])
    entries, err = _list_from_later_task(tmp_path, RUN)
    assert err is None, err
    by_name = {e["name"]: e for e in entries}
    assert set(by_name) == {"triage_verdicts", "notes"}
    assert by_name["triage_verdicts"]["part_type"] == "data"
    assert by_name["triage_verdicts"]["block_id"] == "triage"
    # An index, not the payloads.
    for e in entries:
        assert "data" not in e and "text" not in e and "file_uri" not in e


def test_run_id_reference_to_the_current_run_works_too(tmp_path, no_run_records):
    _task_emits(tmp_path, RUN, "triage",
                [{"part_type": "data", "name": "triage_verdicts", "data": {}}])
    entries, err = _list_from_later_task(tmp_path, RUN, ref=RUN)
    assert err is None, err
    assert [e["name"] for e in entries] == ["triage_verdicts"]


def test_current_run_with_nothing_emitted_is_empty_not_an_error(
        tmp_path, no_run_records):
    entries, err = _list_from_later_task(tmp_path, RUN)
    assert err is None, err
    assert entries == []


def test_another_runs_parts_are_not_listed_as_this_runs(tmp_path, no_run_records):
    _task_emits(tmp_path, OTHER, "triage",
                [{"part_type": "data", "name": "triage_verdicts", "data": {}}])
    entries, err = _list_from_later_task(tmp_path, RUN)
    assert err is None, err
    assert entries == []
    # A foreign run with no record is still an error, not an empty list.
    entries, err = _list_from_later_task(tmp_path, RUN, ref=OTHER)
    assert entries is None
    assert err and "not found" in err


def test_persisted_outputs_win_over_the_live_index(tmp_path, monkeypatch):
    _task_emits(tmp_path, RUN, "triage",
                [{"part_type": "data", "name": "live_only", "data": {}}])
    run = types.SimpleNamespace(id=RUN, artifact=types.SimpleNamespace(
        outputs=[{"part_type": "data", "name": "persisted"}]))

    class FakeStorage:
        def __init__(self, project_dir):
            pass

        def list(self, card_id=None):
            return [run]

        def get(self, run_id):
            return run if run_id == RUN else None

    mod = types.ModuleType("app.storage.task_runs")
    mod.TaskRunStorage = FakeStorage
    monkeypatch.setitem(sys.modules, "app.storage.task_runs", mod)
    entries, err = _list_from_later_task(tmp_path, RUN)
    assert err is None, err
    assert [e["name"] for e in entries] == ["persisted"]


def test_live_index_is_bounded(tmp_path, no_run_records):
    for i in range(ta._LIVE_RUNS_MAX + 5):
        _task_emits(tmp_path, f"cli-{i:012d}", "b",
                    [{"part_type": "text", "name": "n", "text": "t"}])
    assert len(ta._live_parts) == ta._LIVE_RUNS_MAX
