"""``JobManager.scan`` does not read a job it already holds.

Stall reports of 2026-12-05: in each of three captures a default-executor
thread was inside ``spawn_supervisor._work_sync -> JobManager.scan ->
_read_json``.  The supervisor scans the project's job directory for every
conversation it watches on every pass, and ``scan`` read every ``job.json``
each time (1,099 of them in the project the reports came from), only to
find each id already attached.
"""
import json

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
