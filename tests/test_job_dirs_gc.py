"""Job directories expire on their own (app/utils/job_gc.py).

2026-12-19: one project's .ziya/jobs held 637 directories (95 MB, back to
October); only a manual ``ziya jobs gc`` ever removed any.  The scheduler's
system-job loop now runs the same rule periodically.
"""
import asyncio
import json
import os
import sys
import time

import pytest

os.environ.setdefault("ZIYA_TESTING", "1")
pytestmark = pytest.mark.skipif(sys.platform.startswith("win"), reason="POSIX only")


def _job(root, jid, *, age_days, state="exited", pid=0):
    d = root / ".ziya" / "jobs" / jid
    d.mkdir(parents=True)
    (d / "job.json").write_text(json.dumps({
        "job_id": jid, "project_root": str(root), "command": "true",
        "started_at": time.time() - age_days * 86400, "wrapper_pid": pid}))
    (d / "journal.jsonl").write_text("")
    st = {"state": "exited", "exit_code": 0} if state == "exited" else {"state": "running"}
    (d / "status.json").write_text(json.dumps(st))
    return d


@pytest.fixture
def env(tmp_path, monkeypatch):
    root = tmp_path / "proj"
    root.mkdir()
    import app.jobs.manager as m
    monkeypatch.setattr(m, "_MANAGER", None)
    import app.utils.job_gc as g
    monkeypatch.setattr(g, "_cited_job_ids", lambda r: {"job_cited00000"})
    return root


def test_expired_uncited_finished_jobs_are_removed(env):
    from app.utils.job_gc import collect
    from app.jobs.manager import get_job_manager
    old = _job(env, "job_old000000", age_days=40)
    lost = _job(env, "job_lost00000", age_days=40, state="running", pid=0)  # wrapper gone
    new = _job(env, "job_new000000", age_days=1)
    cited = _job(env, "job_cited00000", age_days=90)
    live = _job(env, "job_live00000", age_days=40, state="running", pid=os.getpid())
    r = collect(str(env), 30)
    assert sorted(r["removed"]) == ["job_lost00000", "job_old000000"]
    assert not old.exists() and not lost.exists()
    assert new.exists() and cited.exists() and live.exists()
    # The server's view follows the disk.
    assert sorted(s["job_id"] for s in get_job_manager().list(str(env))) == \
        ["job_cited00000", "job_live00000", "job_new000000"]


def test_only_a_claim_pins_a_job(tmp_path, monkeypatch):
    """Every job records its own exit observation; that pinned 620 of 637
    directories.  A claim derived from the observation pins; text-valued
    inline observations (two in the real ledger) must not make it fail."""
    import app.utils.evidence.store as store
    from app.utils.job_gc import _cited_job_ids
    root = tmp_path / "ledger"
    root.mkdir()
    store._ledgers.clear()
    led = store.ledger_for(str(root))
    o1 = led.record_observation("command", argv=["true"], inline={"job_id": "job_a", "exit_code": 0})
    led.record_observation("command", argv=["true"], inline={"job_id": "job_b", "exit_code": 0})
    led.record_observation("command", argv=["true"], inline="free text, not a job")
    led.record_observation("command", argv=["true"], inline=["a", "list"])
    assert _cited_job_ids([str(root)]) == set()
    led.record_claim("t.x", 1, derivation={"obs_ids": [o1["id"]]})
    store._ledgers.clear()
    assert _cited_job_ids([str(root), str(root)]) == {"job_a"}


def test_dry_run_removes_nothing(env):
    from app.utils.job_gc import collect
    d = _job(env, "job_old000000", age_days=40)
    assert collect(str(env), 30, dry_run=True)["removed"] == ["job_old000000"]
    assert d.exists()


def test_unreadable_ledger_removes_nothing(env, monkeypatch):
    import app.utils.job_gc as g
    def boom(r):
        raise g.LedgerUnreadable("corrupt")
    monkeypatch.setattr(g, "_cited_job_ids", boom)
    d = _job(env, "job_old000000", age_days=40)
    monkeypatch.setattr(g, "_project_roots", lambda: [str(env)])
    out = g.collect_all(30)
    assert out["skipped"] == [str(env)] and out["removed"] == 0 and d.exists()


def test_retain_days_env(monkeypatch):
    from app.utils.job_gc import retain_days
    monkeypatch.delenv("ZIYA_JOBS_RETAIN_DAYS", raising=False)
    assert retain_days() == 30
    monkeypatch.setenv("ZIYA_JOBS_RETAIN_DAYS", "7")
    assert retain_days() == 7
    monkeypatch.setenv("ZIYA_JOBS_RETAIN_DAYS", "0")
    assert retain_days() == 0
    monkeypatch.setenv("ZIYA_JOBS_RETAIN_DAYS", "x")
    assert retain_days() == 30


def test_system_job_is_registered_and_removes(env, monkeypatch, tmp_path):
    """The seam: the scheduler's tick reaches collect_all."""
    import app.agents.system_jobs as sj
    import app.utils.job_gc as g
    monkeypatch.setattr(sj, "_state_path", lambda: tmp_path / "system_jobs.json")
    monkeypatch.setattr(g, "_project_roots", lambda: [str(env)])
    monkeypatch.delenv("ZIYA_JOBS_RETAIN_DAYS", raising=False)
    sj._reset_for_tests()
    sj._ensure_registered()
    monkeypatch.setattr(sj, "_JOBS", [j for j in sj._JOBS if j.name == "job_dirs_gc"])
    d = _job(env, "job_old000000", age_days=40)
    ran = asyncio.run(sj.tick_system_jobs())
    assert ran == ["job_dirs_gc"]
    assert not d.exists()
    sj._reset_for_tests()


def test_system_job_off_when_retention_is_zero(monkeypatch):
    import app.agents.system_jobs as sj
    monkeypatch.setenv("ZIYA_JOBS_RETAIN_DAYS", "0")
    assert sj._job_dirs_gc_gate() is False
