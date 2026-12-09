"""``JobManager.scan`` does not read a job it already holds.

Stall reports of 2026-12-05: in each of three captures a default-executor
thread was inside ``spawn_supervisor._work_sync -> JobManager.scan ->
_read_json``.  The supervisor scans the project's job directory for every
conversation it watches on every pass, and ``scan`` read every ``job.json``
each time (1,099 of them in the project the reports came from), only to
find each id already attached.
"""
import json
import os
import time
from pathlib import Path

import app.jobs.manager as mgr_mod
from app.jobs.manager import JobManager


def _job_dir(proj, job_id):
    d = proj / ".ziya" / "jobs" / job_id
    d.mkdir(parents=True)
    (d / "job.json").write_text(json.dumps({
        "job_id": job_id, "project_root": str(proj), "command": "true",
        "label": job_id, "owner": {"conversation_id": "conv-a"}, "started_at": 1.0}))
    return d


def test_a_second_scan_reads_only_new_job_directories(tmp_path, monkeypatch):
    proj = tmp_path / "proj"
    for i in range(5):
        _job_dir(proj, f"job_{i:012x}")

    reads = []
    real = mgr_mod._read_json

    def counting(path):
        if path.name == "job.json":
            reads.append(path.parent.name)
        return real(path)

    monkeypatch.setattr(mgr_mod, "_read_json", counting)
    m = JobManager()
    assert m.scan(str(proj)) == 5 and len(reads) == 5        # the path ran
    assert m.scan(str(proj)) == 0
    assert len(reads) == 5                                   # 10 without the fix

    # A job another server started since is still found, and only it is read.
    _job_dir(proj, "job_00000000beef")
    assert m.scan(str(proj)) == 1
    assert reads[5:] == ["job_00000000beef"]
    assert {j["job_id"] for j in m.list(project_root=str(proj))} == {
        *(f"job_{i:012x}" for i in range(5)), "job_00000000beef"}


# Stall reports of 2026-12-08: the same scan, now in ``iterdir``: every
# entry of the directory listed per watched conversation per pass.

def _settled(jobs_dir):
    old = time.time() - 60
    os.utime(jobs_dir, (old, old))


def test_an_unchanged_job_directory_is_not_listed_again(tmp_path, monkeypatch):
    proj = tmp_path / "proj"
    for i in range(3):
        _job_dir(proj, f"job_{i:012x}")
    jobs = proj / ".ziya" / "jobs"
    _settled(jobs)
    listed, real = [], Path.iterdir
    monkeypatch.setattr(Path, "iterdir", lambda self: (listed.append(self.name), real(self))[1])
    m = JobManager()
    assert m.scan(str(proj)) == 3 and listed == ["jobs"]     # control: the first scan lists
    assert m.scan(str(proj)) == 0 and listed == ["jobs"]

    # A new job changes the directory's time and is found.
    _job_dir(proj, "job_00000000beef")
    assert m.scan(str(proj)) == 1 and len(listed) == 2
    # A time that recent is not trusted yet: listed again.
    assert m.scan(str(proj)) == 0 and len(listed) == 3
    _settled(jobs)
    assert m.scan(str(proj)) == 0 and len(listed) == 4
    assert m.scan(str(proj)) == 0 and len(listed) == 4


def test_a_job_whose_record_is_written_after_a_scan_is_still_found(tmp_path):
    proj = tmp_path / "proj"
    _job_dir(proj, "job_00000000000a")
    jobs = proj / ".ziya" / "jobs"
    half = jobs / "job_00000000half"
    half.mkdir()                                             # another server, mid-start
    _settled(jobs)
    stamp = jobs.stat().st_mtime_ns
    m = JobManager()
    assert m.scan(str(proj)) == 1
    (half / "job.json").write_text(json.dumps({
        "job_id": "job_00000000half", "project_root": str(proj), "command": "true",
        "owner": {}, "started_at": 1.0}))
    assert jobs.stat().st_mtime_ns == stamp                  # control: the time did not move
    assert m.scan(str(proj)) == 1
