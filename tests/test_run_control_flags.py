"""The executor's cancel and pause checks do not build the run record.

Stall report of 2026-12-07: the event loop was in ExecutionContext.
cancel_requested -> TaskRunStorage.get -> TaskRun(**data), validating a
multi-megabyte record to read one flag, at every block boundary, while
three other threads wanted the GIL.
"""
from types import SimpleNamespace

import pytest

import app.storage.task_runs as tr
from app.agents.block_executor import ExecutionContext
from app.models.task_run import TaskRunCreate
from app.storage.task_runs import TaskRunStorage


@pytest.fixture
def run(tmp_path, monkeypatch):
    monkeypatch.setattr(TaskRunStorage, "_flag_cache", {})
    storage = TaskRunStorage(tmp_path)
    record = storage.create(TaskRunCreate(card_id="c"))
    storage.update_status(record.id, "running")
    return storage, record.id, tmp_path


def _ctx(storage, run_id):
    return SimpleNamespace(storage=storage, run_id=run_id)


def test_flags_are_read_without_building_a_taskrun_and_once_per_change(run, monkeypatch):
    storage, run_id, _ = run
    reads, real_read, real_run = [], TaskRunStorage._read_json, tr.TaskRun
    monkeypatch.setattr(TaskRunStorage, "_read_json",
                        lambda self, p: (reads.append(p.name), real_read(self, p))[1])
    monkeypatch.setattr(tr, "TaskRun", lambda **kw: pytest.fail("built a TaskRun"))
    with pytest.raises(pytest.fail.Exception):
        storage.get(run_id)                              # control: get() does build one
    reads.clear()
    TaskRunStorage._flag_cache.clear()                   # as in a new process

    assert storage.control_flags(run_id) == (False, False)
    assert len(reads) == 1
    for _ in range(5):
        assert storage.control_flags(run_id) == (False, False)
    assert len(reads) == 1                               # unchanged file: a stat only
    # Another instance shares what was read.
    assert TaskRunStorage(storage.runs_dir.parent).control_flags(run_id) == (False, False)
    assert len(reads) == 1

    monkeypatch.setattr(tr, "TaskRun", real_run)
    storage.request_pause(run_id)
    monkeypatch.setattr(tr, "TaskRun", lambda **kw: pytest.fail("built a TaskRun"))
    assert storage.control_flags(run_id) == (False, True)


def test_a_request_from_another_instance_is_seen_at_once(run):
    storage, run_id, project_dir = run
    assert storage.control_flags(run_id) == (False, False)
    other = TaskRunStorage(project_dir)                  # what the cancel endpoint uses
    other.request_pause(run_id)
    assert storage.control_flags(run_id) == (False, True)
    other.request_cancel(run_id)
    assert storage.control_flags(run_id) == (True, True)


def test_a_missing_run_has_no_flags_and_is_not_remembered(run):
    storage, _, _ = run
    assert storage.control_flags("no-such-run") == (False, False)
    assert not any("no-such-run" in key for key in TaskRunStorage._flag_cache)


def test_the_executor_checks_use_the_flags_and_not_get(run, monkeypatch):
    storage, run_id, project_dir = run
    TaskRunStorage(project_dir).request_cancel(run_id)
    monkeypatch.setattr(storage, "get", lambda rid: pytest.fail("read the whole run"))
    ctx = _ctx(storage, run_id)
    assert ExecutionContext.cancel_requested(ctx) is True
    assert ExecutionContext.pause_requested(ctx) is False
    assert ExecutionContext.cancel_requested(_ctx(None, run_id)) is False


def test_a_storage_without_the_method_is_read_as_before():
    record = SimpleNamespace(cancel_requested=True, pause_requested=False)
    ctx = _ctx(SimpleNamespace(get=lambda rid: record), "r")
    assert ExecutionContext.cancel_requested(ctx) is True
    assert ExecutionContext.pause_requested(ctx) is False


def test_a_write_from_this_process_is_not_read_back(run, monkeypatch):
    """Stall report of 2026-12-23: the loop in control_flags -> _read_json,
    re-reading the record the executor had just written itself."""
    storage, run_id, _ = run
    reads, real_read = [], TaskRunStorage._read_json
    assert storage.control_flags(run_id) == (False, False)
    storage.request_pause(run_id)
    monkeypatch.setattr(TaskRunStorage, "_read_json",
                        lambda self, p: (reads.append(p.name), real_read(self, p))[1])
    assert storage.control_flags(run_id) == (False, True)
    assert reads == []


def test_a_write_from_this_process_is_not_read_back_after_the_recheck_window(run, monkeypatch):
    """Stall log of 2026-12-25: control_flags -> _read_json on the loop.  A
    write noted its flags with no file stamp, so the first check after
    FLAG_RECHECK_SECS saw a stamp that "differed" and re-read the whole
    record, once after every write the executor made itself."""
    storage, run_id, _ = run
    reads, real_read = [], TaskRunStorage._read_json
    monkeypatch.setattr(TaskRunStorage, "FLAG_RECHECK_SECS", 0.0)
    storage.request_pause(run_id)
    storage.record_activity(run_id, note="still going")
    monkeypatch.setattr(TaskRunStorage, "_read_json",
                        lambda self, p: (reads.append(p.name), real_read(self, p))[1])
    for _ in range(3):
        assert storage.control_flags(run_id) == (False, True)
    assert reads == []
    # The path ran: a change it did not make is still read.
    monkeypatch.setattr(TaskRunStorage, "_read_json", real_read)
    from app.storage.base import BaseStorage
    monkeypatch.setattr(TaskRunStorage, "_write_json", BaseStorage._write_json)
    TaskRunStorage(storage.runs_dir.parent).request_cancel(run_id)
    monkeypatch.setattr(TaskRunStorage, "_read_json",
                        lambda self, p: (reads.append(p.name), real_read(self, p))[1])
    assert storage.control_flags(run_id) == (True, True)
    assert len(reads) == 1


def test_checks_share_one_look_and_another_process_is_seen_after_it(run, monkeypatch):
    from app.storage.base import BaseStorage
    storage, run_id, project_dir = run
    stats, real_stat = [], type(storage._run_file(run_id)).stat
    name = storage._run_file(run_id).name

    def stat(self, *a, **k):
        if self.name == name:
            stats.append(self)
        return real_stat(self, *a, **k)

    monkeypatch.setattr(type(storage._run_file(run_id)), "stat", stat)
    for _ in range(20):
        assert storage.control_flags(run_id) == (False, False)
    assert stats == []                                   # the fixture's write is fresh

    # A writer in another process: the file changes, this process is not told.
    monkeypatch.setattr(TaskRunStorage, "_write_json", BaseStorage._write_json)
    TaskRunStorage(project_dir).request_cancel(run_id)
    stats.clear()
    assert storage.control_flags(run_id) == (False, False)
    monkeypatch.setattr(TaskRunStorage, "FLAG_RECHECK_SECS", 0.0)
    assert storage.control_flags(run_id) == (True, False)
    assert stats
