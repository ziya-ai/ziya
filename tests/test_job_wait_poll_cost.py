"""What a job waiter costs while it polls (fifth stall report of 2026-12-06).

Seventeen job_wait threads each called job.state() every 0.2 s, and each
state() did ``import psutil`` in a venv where psutil was missing: a full
sys.path search under the import lock, every time.
"""
import builtins
import time

from app.jobs import manager as mgr


def test_a_missing_psutil_is_searched_for_once(monkeypatch):
    real, tries = builtins.__import__, []

    def fake(name, *a, **k):
        if name == "psutil":
            tries.append(name)
            raise ImportError("No module named 'psutil'")
        return real(name, *a, **k)

    monkeypatch.setattr(mgr, "_PSUTIL", None)
    monkeypatch.setattr(builtins, "__import__", fake)
    assert [mgr._pid_start_time(1) for _ in range(3)] == [None, None, None]
    assert tries == ["psutil"]


def test_a_present_psutil_still_answers(monkeypatch):
    import os
    monkeypatch.setattr(mgr, "_PSUTIL", None)
    assert mgr._pid_start_time(os.getpid()) > 0          # control: the probe works


def test_a_waiter_checks_for_a_lost_job_every_few_seconds_not_every_slice(tmp_path, monkeypatch):
    monkeypatch.setattr(mgr, "LOST_CHECK_S", 0.5)
    job_dir = tmp_path / "job_x"
    job_dir.mkdir()
    job = mgr.Job(job_dir, {"job_id": "job_x", "project_root": str(tmp_path)})
    calls = []

    def state():
        calls.append(time.monotonic())
        return {"state": "running", "job_id": "job_x"}

    job.state = state
    m = mgr.JobManager()
    m._jobs["job_x"] = job
    m._scanned_roots.add(str(tmp_path))
    t0 = time.monotonic()
    r = m.wait("job_x", until=["exit"], timeout_s=1.2)
    assert r["reason"] == "timeout" and time.monotonic() - t0 >= 1.1
    # 1.2 s of 0.2 s slices is 6 polls; checks at 0, 0.5 and 1.0 s, plus the
    # one after the loop.
    assert 2 <= len(calls) <= 4, len(calls)


def test_a_lost_job_is_still_reported(tmp_path, monkeypatch):
    monkeypatch.setattr(mgr, "LOST_CHECK_S", 0.3)
    job_dir = tmp_path / "job_y"
    job_dir.mkdir()
    job = mgr.Job(job_dir, {"job_id": "job_y", "project_root": str(tmp_path)})
    job.state = lambda: {"state": "lost", "job_id": "job_y"}
    m = mgr.JobManager()
    m._jobs["job_y"] = job
    m._scanned_roots.add(str(tmp_path))
    r = m.wait("job_y", until=["exit"], timeout_s=5)
    assert r["reason"] == "lost" and r["still_running"] is False
