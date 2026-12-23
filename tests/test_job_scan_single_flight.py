"""One scan of a project's job directories at a time, and cheap state checks.

Stall reports of 2026-12-21 (twelve in ten minutes, one server process):

  * Reports 1 to 11: 16 to 30 default-executor and AnyIO workers at once in
    ``JobManager.scan``, nearly all at the two ``with self._lock:`` lines of
    its per-directory loop.  They came through ``_ensure_scanned`` (the
    status index poll, ``start``, ``list``, ``get``), which started a scan
    for every caller that arrived before the first scan had ended, and each
    scan took the manager's lock twice per directory.  No ``to_thread`` job
    started for 3 to 7 s.
  * Report 12: 31 workers in ``Job.state -> status_file -> _read_json``,
    from ``list`` and from ``start``, which counted running jobs in two
    passes (the caller's own, then all) and so asked the caller's own jobs
    for their state twice.

What must hold:
  - callers that need a root scanned share one scan;
  - a scan takes the manager's lock a fixed number of times, not once per
    directory;
  - a running job's status.json is parsed again only when it was replaced,
    and a replaced one is seen;
  - ``start`` asks each job for its state once.
"""
import json
import os
import threading
import time
from pathlib import Path

import pytest

import app.jobs.manager as mgr_mod
from app.jobs.manager import Job, JobError, JobManager


def _job_dir(proj, job_id, **meta):
    d = proj / ".ziya" / "jobs" / job_id
    d.mkdir(parents=True)
    (d / "job.json").write_text(json.dumps({
        "job_id": job_id, "project_root": str(proj), "command": "true",
        "label": job_id, "owner": {"conversation_id": "conv-a"}, "started_at": 1.0,
        **meta}))
    return d


def _together(n, fn):
    """Run ``fn`` on ``n`` threads released at the same moment."""
    gate = threading.Barrier(n)
    out, errors = [], []

    def run():
        try:
            gate.wait(5)
            out.append(fn())
        except Exception as e:  # noqa: BLE001 -- reported by the caller
            errors.append(e)

    threads = [threading.Thread(target=run) for _ in range(n)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(20)
    assert not errors, errors
    assert len(out) == n                                     # every caller returned
    return out


@pytest.fixture
def slow_reads(monkeypatch):
    """Every job.json read takes 5 ms and is recorded."""
    reads, real = [], mgr_mod._read_json

    def reading(path):
        if path.name == "job.json":
            reads.append(path.parent.name)
            time.sleep(0.005)
        return real(path)

    monkeypatch.setattr(mgr_mod, "_read_json", reading)
    return reads


# ── one scan for every caller that needs the root ───────────────────────

def test_callers_arriving_together_share_one_first_scan(tmp_path, slow_reads):
    proj = tmp_path / "proj"
    ids = {f"job_{i:012x}" for i in range(8)}
    for job_id in ids:
        _job_dir(proj, job_id)
    m = JobManager()
    listings = _together(6, lambda: {j["job_id"] for j in m.list(project_root=str(proj))})
    assert all(found == ids for found in listings)           # nobody saw a partial scan
    # Each record is read once.  Unpatched, every caller read the records
    # the others had not attached yet: well over 8.
    assert sorted(slow_reads) == sorted(ids)


def test_the_directory_is_listed_once_for_them(tmp_path, monkeypatch, slow_reads):
    proj = tmp_path / "proj"
    for i in range(4):
        _job_dir(proj, f"job_{i:012x}")
    listed, real = [], Path.iterdir
    monkeypatch.setattr(Path, "iterdir",
                        lambda self: (listed.append(self.name), real(self))[1])
    m = JobManager()
    _together(5, lambda: m.get("job_000000000000", str(proj)).id)
    assert listed == ["jobs"]                                # 5 without the fix


def test_direct_scans_take_turns_and_attach_each_job_once(tmp_path, slow_reads):
    """``scan`` is also called directly (spawn supervisor, job GC)."""
    proj = tmp_path / "proj"
    for i in range(8):
        _job_dir(proj, f"job_{i:012x}")
    m = JobManager()
    attached = _together(4, lambda: m.scan(str(proj)))
    assert sum(attached) == 8 and sorted(attached)[-1] == 8  # one scan found them all
    assert len(slow_reads) == 8


def test_a_scan_started_after_a_new_job_still_finds_it(tmp_path):
    proj = tmp_path / "proj"
    _job_dir(proj, "job_00000000000a")
    m = JobManager()
    assert m.scan(str(proj)) == 1
    _job_dir(proj, "job_00000000000b")
    assert m.scan(str(proj)) == 1
    assert {j["job_id"] for j in m.list(str(proj))} == {"job_00000000000a", "job_00000000000b"}


# ── the manager's lock is not taken per directory ───────────────────────

class _CountingLock:
    def __init__(self, lock):
        self._lock, self.taken = lock, 0

    def __enter__(self):
        self.taken += 1
        return self._lock.__enter__()

    def __exit__(self, *exc):
        return self._lock.__exit__(*exc)


def test_a_rescan_of_known_jobs_takes_the_lock_a_fixed_number_of_times(tmp_path):
    proj = tmp_path / "proj"
    for i in range(40):
        _job_dir(proj, f"job_{i:012x}")
    m = JobManager()
    assert m.scan(str(proj)) == 40
    counting = _CountingLock(m._lock)
    m._lock = counting
    # The directory changed a moment ago, so its time is not trusted and
    # every entry is looked at again.
    assert m.scan(str(proj)) == 0
    assert 1 <= counting.taken <= 3, counting.taken          # 40 or more without the fix


# ── a running job's status is parsed once per write ─────────────────────

def _write_status(job_dir, data):
    tmp = job_dir / "status.json.tmp"                        # as ziya-jobwrap does
    tmp.write_text(json.dumps(data))
    os.replace(tmp, job_dir / "status.json")


@pytest.fixture
def running_job(tmp_path):
    me = os.getpid()
    d = tmp_path / "job_run"
    d.mkdir()
    job = Job(d, {"job_id": "job_run", "project_root": str(tmp_path), "started_at": time.time(),
                  "wrapper_pid": me, "wrapper_start_time": mgr_mod._pid_start_time(me)})
    _write_status(d, {"pgid": 4242})
    return job


def test_an_unchanged_status_file_is_parsed_once(running_job, monkeypatch):
    parsed, real = [], mgr_mod._read_json
    monkeypatch.setattr(mgr_mod, "_read_json", lambda p: (parsed.append(p.name), real(p))[1])
    states = [running_job.state() for _ in range(6)]
    assert all(s["state"] == "running" and s["pgid"] == 4242 for s in states)
    assert parsed == ["status.json"]                         # six without the fix


def test_the_exit_the_wrapper_writes_is_seen(running_job):
    assert running_job.state()["state"] == "running"
    _write_status(running_job.dir, {"state": "exited", "exit_code": 3, "pgid": 4242,
                                    "duration_s": 1.5, "reason": "exit"})
    st = running_job.state()
    assert st["state"] == "exited" and st["exit_code"] == 3


def test_a_status_file_that_appears_later_is_read(tmp_path):
    me = os.getpid()
    d = tmp_path / "job_new"
    d.mkdir()
    job = Job(d, {"job_id": "job_new", "project_root": str(tmp_path), "started_at": time.time(),
                  "wrapper_pid": me, "wrapper_start_time": mgr_mod._pid_start_time(me)})
    assert job.state()["pgid"] is None                       # the wrapper has not written yet
    _write_status(d, {"pgid": 77})
    assert job.state()["pgid"] == 77


# ── start() asks each job once ──────────────────────────────────────────

def test_start_reads_each_jobs_state_once_for_both_limits(tmp_path, monkeypatch):
    proj = tmp_path / "proj"
    proj.mkdir()
    monkeypatch.setenv("ZIYA_USER_CODEBASE_DIR", str(proj))
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    (tmp_path / "home").mkdir()
    monkeypatch.setenv("ZIYA_JOBS_MAX_RUNNING", "3")
    from app.context import set_project_root
    set_project_root(str(proj))
    import app.jobs.policy as pol_mod
    pol_mod._POLICY = pol_mod._ShellPolicy()

    m = JobManager()
    asked = {}
    for i, conv in enumerate(["mine", "mine", "other"]):
        job_id = f"job_{i:012x}"
        job = Job(tmp_path / job_id, {"job_id": job_id, "project_root": str(proj),
                                      "owner": {"conversation_id": conv}})

        def state(job_id=job_id, conv=conv):
            asked[job_id] = asked.get(job_id, 0) + 1
            return {"job_id": job_id, "state": "running", "owner": {"conversation_id": conv},
                    "started_at": 1.0, "label": job_id}

        job.state = state
        m._jobs[job_id] = job
    with pytest.raises(JobError) as refused:
        m.start("echo hi", project_root=str(proj), owner={"conversation_id": "mine"})
    assert refused.value.code == "limit" and "3 jobs already running" in str(refused.value)
    # The caller's own two jobs were asked twice without the fix.
    assert asked == {f"job_{i:012x}": 1 for i in range(3)}


def test_the_per_owner_limit_still_refuses_first(tmp_path, monkeypatch):
    proj = tmp_path / "proj"
    proj.mkdir()
    monkeypatch.setenv("ZIYA_USER_CODEBASE_DIR", str(proj))
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    (tmp_path / "home").mkdir()
    monkeypatch.setenv("ZIYA_JOBS_MAX_PER_OWNER", "2")
    from app.context import set_project_root
    set_project_root(str(proj))
    import app.jobs.policy as pol_mod
    pol_mod._POLICY = pol_mod._ShellPolicy()

    m = JobManager()
    for i, conv in enumerate(["mine", "mine", "other"]):
        job_id = f"job_{i:012x}"
        job = Job(tmp_path / job_id, {"job_id": job_id, "project_root": str(proj),
                                      "owner": {"conversation_id": conv}})
        job.state = lambda job_id=job_id, conv=conv: {
            "job_id": job_id, "state": "running", "owner": {"conversation_id": conv}}
        m._jobs[job_id] = job
    with pytest.raises(JobError) as refused:
        m.start("echo hi", project_root=str(proj), owner={"conversation_id": "mine"})
    assert "for this owner" in str(refused.value)
    # Another owner is under its limit and under the server's: it is admitted
    # as far as the limits go (control: the count is per owner).
    with pytest.raises(JobError) as other:
        monkeypatch.setenv("ZIYA_JOBS_MAX_RUNNING", "3")
        m.start("echo hi", project_root=str(proj), owner={"conversation_id": "other"})
    assert "for this owner" not in str(other.value) and "3 jobs already running" in str(other.value)
