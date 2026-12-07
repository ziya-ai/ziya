"""Hashing a finished job's outputs does not hold the job manager's lock.

Stall report of 2026-12-06: one thread was in ``kill -> _record_exit ->
_sha256`` over a declared output directory (up to 10,000 files) while
holding ``JobManager._lock``.  Ten default-executor threads and four
request threads waited for that lock in ``get``, ``list``, ``_running``,
``scan`` and ``_record_exit``: every job tool, the job rail's poll and the
spawn supervisor's pass, for as long as the hashing took.
"""
import json
import threading

import app.jobs.manager as mgr_mod
from app.jobs.manager import Job, JobManager


def _job(proj, job_id, outputs):
    d = proj / ".ziya" / "jobs" / job_id
    d.mkdir(parents=True)
    meta = {"job_id": job_id, "project_root": str(proj), "command": "true", "cwd": str(proj),
            "label": job_id, "owner": {"conversation_id": "conv-a"}, "started_at": 1.0,
            "outputs": outputs}
    (d / "job.json").write_text(json.dumps(meta))
    return Job(d, meta)


def _finishes(fn, within=5.0):
    out = {}
    t = threading.Thread(target=lambda: out.setdefault("value", fn()), daemon=True)
    t.start()
    t.join(within)
    return (not t.is_alive()), out.get("value")


def test_other_job_calls_proceed_while_one_jobs_outputs_are_hashed(tmp_path, monkeypatch):
    proj = tmp_path / "proj"
    big = tmp_path / "big.bin"
    big.write_bytes(b"x" * 10)
    m = JobManager()
    slow = _job(proj, "job_00000000aaaa", [str(big)])
    other = _job(proj, "job_00000000bbbb", [])
    m._jobs = {slow.id: slow, other.id: other}
    m._scanned_roots.add(str(proj))

    hashing, release = threading.Event(), threading.Event()
    real = mgr_mod._sha256

    def slow_sha(path):
        hashing.set()
        release.wait(30)
        return real(path)

    monkeypatch.setattr(mgr_mod, "_sha256", slow_sha)
    state = {"state": "exited", "exit_code": 0}
    recorder = threading.Thread(target=m._record_exit, args=(slow, state), daemon=True)
    recorder.start()
    try:
        assert hashing.wait(5)                              # the hashing is under way
        done, jobs = _finishes(lambda: m.list())
        assert done, "list() waited for another job's output hashing"
        assert {j["job_id"] for j in jobs} == {slow.id, other.id}
        assert _finishes(lambda: m.get(other.id))[0]
        assert _finishes(lambda: m._running(lambda j: True))[0]
        # A second recorder of the SAME job still waits: one observation per exit.
        assert _finishes(lambda: m._record_exit(slow, state), within=0.5)[0] is False
    finally:
        release.set()
    recorder.join(10)
    assert not recorder.is_alive()
