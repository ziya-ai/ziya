"""Pending deletes are committed by one sweeper thread, not a Timer thread
per file (stall report of 2026-12-06: a mass delete started hundreds)."""
import threading
import time

import pytest

import app.utils.file_watcher as fw
from app.utils.file_state_manager import FileStateManager


@pytest.fixture
def handler(tmp_path, monkeypatch):
    h = fw.FileChangeHandler(FileStateManager(), str(tmp_path))
    committed = []
    monkeypatch.setattr(h, "_commit_pending_delete",
                        lambda rel, abs_path, _real=h._commit_pending_delete:
                        committed.append(rel))
    return h, committed


def _wait_for(cond, s=3.0):
    end = time.monotonic() + s
    while time.monotonic() < end and not cond():
        time.sleep(0.02)
    return cond()


def test_a_mass_delete_uses_one_thread(handler, tmp_path):
    h, committed = handler
    before = threading.active_count()
    started = []
    real_start = threading.Thread.start
    threading.Thread.start = lambda self: (started.append(self.name), real_start(self))[1]
    try:
        for i in range(200):
            h._schedule_pending_delete(f"f{i}.py", str(tmp_path / f"f{i}.py"))
    finally:
        threading.Thread.start = real_start
    assert len(started) <= 1, len(started)              # was one per file
    assert _wait_for(lambda: len(committed) == 200)     # control: all committed
    assert _wait_for(lambda: threading.active_count() <= before)   # the sweeper exits


def test_a_recreated_file_is_not_committed(handler, tmp_path):
    h, committed = handler
    h._schedule_pending_delete("a.py", str(tmp_path / "a.py"))
    h._cancel_pending_delete("a.py")
    h._schedule_pending_delete("b.py", str(tmp_path / "b.py"))
    assert _wait_for(lambda: committed == ["b.py"])
    time.sleep(0.3)
    assert committed == ["b.py"]


def test_the_grace_period_is_kept(handler, tmp_path):
    h, committed = handler
    t0 = time.monotonic()
    h._schedule_pending_delete("c.py", str(tmp_path / "c.py"))
    assert _wait_for(lambda: committed == ["c.py"])
    assert time.monotonic() - t0 >= 0.19
