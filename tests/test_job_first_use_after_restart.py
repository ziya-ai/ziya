"""The first use of the job manager after a restart.

Two stall reports of 2026-12-21, from a build that already scanned a
project's job directories one thread at a time ("default executor did not
start a job for 3s" in both):

  * 16 of the default executor's 22 workers were job tool calls
    (``JobManager.start``, ``list``) waiting for the one scan to end.  The
    scan was no longer repeated, but its waiters still held the workers.
  * 21 of 22 were in ``start -> _running_jobs -> Job.state -> _status ->
    _read_json``.  After a restart no job's final state is known, so the
    first caller to ask reads every job's status.json, and so does every
    other caller that asks before it has finished.  Measured on 429 job
    directories: 20 callers at once made 2,859 reads.

What must hold:
  - a scan leaves every exited job with its final state, read once, so the
    callers that follow read nothing;
  - a job that is still running is not frozen by that;
  - the scan does not resolve the project root once per job;
  - job tool calls run on the job pool, with the caller's context, and are
    not held up by a full default executor.
"""
import asyncio
import contextvars
import json
import os
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor

import pytest

import app.jobs.manager as mgr_mod
from app.jobs.manager import JobManager

pytestmark = pytest.mark.skipif(sys.platform.startswith("win"), reason="POSIX only")


def _job_dir(proj, job_id, status=None, **meta):
    d = proj / ".ziya" / "jobs" / job_id
    d.mkdir(parents=True)
    (d / "job.json").write_text(json.dumps({
        "job_id": job_id, "project_root": os.path.realpath(proj), "command": "true",
        "label": job_id, "owner": {"conversation_id": "conv-a"}, "started_at": 1.0,
        **meta}))
    if status is not None:
        (d / "status.json").write_text(json.dumps(status))
    return d


EXITED = {"state": "exited", "exit_code": 0, "pgid": 4242, "duration_s": 1.0, "reason": "exit"}


@pytest.fixture
def reads(monkeypatch):
    """The files ``_read_json`` is asked for, as ``job_x/status.json``."""
    seen, real = [], mgr_mod._read_json

    def counting(path):
        seen.append(f"{path.parent.name}/{path.name}")
        return real(path)

    monkeypatch.setattr(mgr_mod, "_read_json", counting)
    return seen


def _status_reads(reads):
    return [r for r in reads if r.endswith("/status.json")]


# ── a scan leaves the final states behind ───────────────────────────────

def test_callers_after_a_scan_read_no_status_file(tmp_path, reads):
    proj = tmp_path / "proj"
    ids = [f"job_{i:012x}" for i in range(12)]
    for job_id in ids:
        _job_dir(proj, job_id, status=dict(EXITED, exit_code=7))
    m = JobManager()
    assert m.scan(str(proj)) == 12
    # The scan read each status once: the cost has moved, not grown.
    assert sorted(_status_reads(reads)) == sorted(f"{j}/status.json" for j in ids)
    del reads[:]

    gate = threading.Barrier(8)
    got = []

    def caller():
        gate.wait(5)
        got.append(m.list(project_root=str(proj)))

    threads = [threading.Thread(target=caller) for _ in range(8)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(20)
    # The path ran and its result is whole ...
    assert len(got) == 8
    for listing in got:
        assert sorted(j["job_id"] for j in listing) == ids
        assert all(j["state"] == "exited" and j["exit_code"] == 7 for j in listing)
    # ... and nobody read a file for it.  96 status reads without the fix.
    assert reads == []
    assert m._running_jobs(lambda j: True) == [] and reads == []


def test_a_running_job_attached_by_a_scan_is_still_seen_to_exit(tmp_path):
    proj = tmp_path / "proj"
    me = os.getpid()
    d = _job_dir(proj, "job_00000000000a", status={"pgid": 77}, started_at=time.time(),
                 wrapper_pid=me, wrapper_start_time=mgr_mod._pid_start_time(me))
    m = JobManager()
    assert m.scan(str(proj)) == 1
    job = m.get("job_00000000000a")
    assert job.state()["state"] == "running" and job.state()["pgid"] == 77
    tmp = d / "status.json.tmp"                              # as ziya-jobwrap writes it
    tmp.write_text(json.dumps(dict(EXITED, exit_code=3)))
    os.replace(tmp, d / "status.json")
    st = job.state()
    assert st["state"] == "exited" and st["exit_code"] == 3


def test_a_job_with_no_status_and_no_wrapper_is_attached_as_lost(tmp_path):
    proj = tmp_path / "proj"
    _job_dir(proj, "job_00000000000b", wrapper_pid=0)
    m = JobManager()
    assert m.scan(str(proj)) == 1
    assert m.get("job_00000000000b").state()["state"] == "lost"


def test_a_job_whose_state_cannot_be_read_is_attached_all_the_same(tmp_path, monkeypatch):
    proj = tmp_path / "proj"
    _job_dir(proj, "job_00000000000c", status=EXITED)
    real = mgr_mod.Job.state

    def failing_once(self, _count=[0]):
        _count[0] += 1
        if _count[0] == 1:
            raise RuntimeError("status unreadable")
        return real(self)

    monkeypatch.setattr(mgr_mod.Job, "state", failing_once)
    m = JobManager()
    assert m.scan(str(proj)) == 1
    assert m.get("job_00000000000c").state()["state"] == "exited"


# ── the root is resolved once ───────────────────────────────────────────

def test_a_scan_does_not_resolve_the_root_once_per_job(tmp_path, monkeypatch):
    proj = tmp_path / "proj"
    for i in range(10):
        _job_dir(proj, f"job_{i:012x}", status=EXITED)
    resolved, real = [], os.path.realpath

    def counting(path, *a, **k):
        resolved.append(str(path))
        return real(path, *a, **k)

    monkeypatch.setattr(mgr_mod.os.path, "realpath", counting)
    m = JobManager()
    assert m.scan(str(proj)) == 10
    assert len(resolved) <= 2, resolved                      # 11 without the fix
    # And the jobs are still found under their root.
    assert len(m.list(project_root=str(proj))) == 10


def test_a_job_recorded_under_another_root_keeps_that_root(tmp_path):
    proj, other = tmp_path / "proj", tmp_path / "other"
    other.mkdir()
    _job_dir(proj, "job_00000000000d", status=EXITED, project_root=str(other))
    _job_dir(proj, "job_00000000000e", status=EXITED)
    m = JobManager()
    assert m.scan(str(proj)) == 2
    assert [j["job_id"] for j in m.list(project_root=str(proj))] == ["job_00000000000e"]
    assert m.get("job_00000000000d").root_real == os.path.realpath(other)


# ── the record reader ───────────────────────────────────────────────────

def test_read_json_reads_what_was_written(tmp_path, monkeypatch):
    p = tmp_path / "job.json"
    record = {"job_id": "job_x", "label": "é 日本語 ⏱️", "n": [1, 2, 3], "nested": {"a": None}}
    p.write_text(json.dumps(record, ensure_ascii=False), encoding="utf-8")
    assert mgr_mod._read_json(p) == record
    # A record larger than one chunk is read whole.
    monkeypatch.setattr(mgr_mod, "_READ_CHUNK", 16)
    assert mgr_mod._read_json(p) == record
    big = {"job_id": "job_y", "command": "x" * 200_000}
    p.write_text(json.dumps(big))
    monkeypatch.setattr(mgr_mod, "_READ_CHUNK", 1 << 16)
    assert mgr_mod._read_json(p) == big


def test_read_json_is_none_for_what_is_not_a_record(tmp_path):
    assert mgr_mod._read_json(tmp_path / "absent.json") is None
    for text in ("", "{not json", "[1, 2]", '"text"', '{"a": 1} trailing'):
        p = tmp_path / "x.json"
        p.write_text(text)
        assert mgr_mod._read_json(p) is None, text
    assert mgr_mod._read_json(tmp_path) is None              # a directory


def test_read_json_leaves_no_descriptor_open(tmp_path):
    p = tmp_path / "x.json"
    p.write_text('{"a": 1}')
    before = len(os.listdir("/dev/fd"))
    for _ in range(200):
        mgr_mod._read_json(p)
        mgr_mod._read_json(tmp_path / "absent.json")
    assert len(os.listdir("/dev/fd")) <= before + 1


# ── job tool calls run on the job pool ──────────────────────────────────

@pytest.fixture
def proj(tmp_path, monkeypatch):
    root = tmp_path / "proj"
    root.mkdir()
    monkeypatch.setenv("ZIYA_USER_CODEBASE_DIR", str(root))
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    (tmp_path / "home").mkdir()
    from app.context import set_project_root
    set_project_root(str(root))
    import app.jobs.policy as pol_mod
    mgr_mod._MANAGER = None
    pol_mod._POLICY = pol_mod._ShellPolicy()
    yield root
    try:
        for st in mgr_mod.get_job_manager().list(str(root)):
            if st["state"] == "running":
                mgr_mod.get_job_manager().kill(st["job_id"])
    except Exception:  # noqa: BLE001
        pass


def _threads_of(monkeypatch, *names):
    """Record the thread each named JobManager method runs on."""
    seen = {}
    for name in names:
        real = getattr(JobManager, name)

        def recording(self, *a, _real=real, _name=name, **k):
            seen.setdefault(_name, []).append(threading.current_thread().name)
            return _real(self, *a, **k)

        monkeypatch.setattr(JobManager, name, recording)
    return seen


def test_the_job_tools_call_the_manager_on_the_job_pool(proj, monkeypatch):
    from app.mcp.tools import job_tools
    seen = _threads_of(monkeypatch, "start", "list", "get", "read", "kill")

    async def main():
        started = await job_tools.JobStartTool().execute(
            command="sleep 30", _workspace_path=str(proj), conversation_id="conv-a")
        assert started.get("ok"), started
        jid = started["job_id"]
        listed = await job_tools.JobStatusTool().execute(
            _workspace_path=str(proj), conversation_id="conv-a", mine_only=False)
        one = await job_tools.JobStatusTool().execute(job_id=jid, _workspace_path=str(proj))
        page = await job_tools.JobReadTool().execute(job_id=jid, _workspace_path=str(proj))
        killed = await job_tools.JobKillTool().execute(job_id=jid, _workspace_path=str(proj))
        return jid, listed, one, page, killed

    jid, listed, one, page, killed = asyncio.run(main())
    # The results reach the tool's caller ...
    assert any(j["job_id"] == jid for j in listed.get("jobs", [])), listed
    assert one.get("ok") and one["job_id"] == jid
    assert page.get("ok") and killed.get("ok") and killed.get("killed") is True
    # ... and every manager call ran on the job pool.
    assert set(seen) == {"start", "list", "get", "read", "kill"}
    for name, threads in seen.items():
        assert all(t.startswith("ziya-job-call") for t in threads), (name, threads)


def test_a_full_default_executor_does_not_hold_up_a_job_tool(proj):
    from app.mcp.tools import job_tools
    release = threading.Event()

    async def main():
        loop = asyncio.get_running_loop()
        loop.set_default_executor(ThreadPoolExecutor(max_workers=1))
        blocker = asyncio.ensure_future(asyncio.to_thread(release.wait, 20))
        await asyncio.sleep(0.05)                            # the one worker is taken
        # Control: a to_thread job cannot start now.
        probe = asyncio.ensure_future(asyncio.to_thread(lambda: "ran"))
        await asyncio.sleep(0.2)
        assert not probe.done()
        try:
            return await asyncio.wait_for(
                job_tools.JobStatusTool().execute(_workspace_path=str(proj), mine_only=False), 5)
        finally:
            release.set()
            await asyncio.gather(blocker, probe)

    out = asyncio.run(main())                                # times out without the fix
    assert out.get("ok") and out.get("jobs") == []


def test_a_refusal_still_reaches_the_tools_caller(proj):
    from app.mcp.tools import job_tools
    out = asyncio.run(job_tools.JobStatusTool().execute(
        job_id="job_does_not_exist", _workspace_path=str(proj)))
    assert out.get("ok") is False and "no job" in json.dumps(out)


def test_call_async_runs_with_the_callers_context():
    var = contextvars.ContextVar("job_call_test", default="unset")

    def read():
        return var.get(), threading.current_thread().name

    async def main():
        var.set("from the caller")
        return await mgr_mod.call_async(read)

    value, thread = asyncio.run(main())
    assert value == "from the caller" and thread.startswith("ziya-job-call")
