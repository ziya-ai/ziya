"""
Internal periodic system jobs — interval-gated background work that rides
the task-scheduler's single-writer loop (app/agents/task_scheduler.py).

This is the minimal first step toward a general user-task/workflow cron
kernel.  The registry interface is deliberately a superset target: a job
is just (name, interval, gate, run).  Today the only registered job is
memory-organize; later, user-authored scheduled workflows become
additional registered jobs without changing the loop integration.

Why a separate layer from Task Cards:
  - Task Cards fire user-defined TaskRuns and live per-project.
  - System jobs are process-internal maintenance (organize memory, etc.),
    gated on runtime config, with their own state file.

Single-writer guarantee: tick_system_jobs() is only ever called from the
scheduler loop, which holds ~/.ziya/scheduler.lock.  So across multiple
Ziya servers sharing a home, exactly one fires these jobs.

State lives at ~/.ziya/system_jobs.json:
    {
      "<job_name>": {
        "last_check_ms": 17000...,   # last time the (maybe-expensive) gate ran
        "last_run_ms": 17000...,     # last time the job actually executed
        "runs_so_far": 12
      }, ...
    }

The interval gates the *check* cadence (the gate predicate is evaluated at
most once per interval), so a per-tick (15s) loop doesn't run an O(N) store
scan every tick.  The gate then decides whether work actually happens.
"""
from __future__ import annotations

import asyncio
import json
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Awaitable, Callable, Dict, List, Optional

from ..utils.logging_utils import logger
from ..utils.paths import get_ziya_home


def _now_ms() -> int:
    return int(time.time() * 1000)


@dataclass
class SystemJob:
    """A registered internal periodic job.

    name:       stable key for state persistence and logging.
    interval_s: minimum seconds between gate evaluations (check cadence).
    gate:       sync predicate — return True when the job should run NOW.
                Evaluated at most once per interval.  Keep store scans here,
                not in run(), so they don't run every loop tick.
    run:        async work.  Exceptions are caught and logged, never fatal.
    """
    name: str
    interval_s: int
    gate: Callable[[], bool]
    run: Callable[[], Awaitable[None]]


_JOBS: List[SystemJob] = []
_registered = False


def register_system_job(job: SystemJob) -> None:
    """Register a job.  Idempotent by name — re-registering replaces."""
    global _JOBS
    _JOBS = [j for j in _JOBS if j.name != job.name]
    _JOBS.append(job)


def _state_path() -> Path:
    return get_ziya_home() / "system_jobs.json"


def _read_state() -> Dict[str, Dict[str, Any]]:
    p = _state_path()
    if not p.exists():
        return {}
    try:
        data = json.loads(p.read_text())
        return data if isinstance(data, dict) else {}
    except (OSError, json.JSONDecodeError) as e:
        logger.warning(f"system_jobs state read failed: {e}")
        return {}


def _write_state(state: Dict[str, Dict[str, Any]]) -> None:
    p = _state_path()
    try:
        p.parent.mkdir(parents=True, exist_ok=True)
        tmp = p.with_suffix(".tmp")
        tmp.write_text(json.dumps(state, indent=2))
        tmp.replace(p)
    except OSError as e:
        logger.warning(f"system_jobs state write failed: {e}")


async def tick_system_jobs(now_ms: Optional[int] = None) -> List[str]:
    """Evaluate all registered jobs.  For each job whose check-interval has
    elapsed, run its gate; if the gate passes, execute it.  Returns the list
    of job names that actually ran this tick (for tests / observability).

    Per-job isolation: one job's failure never blocks another.
    """
    _ensure_registered()
    if now_ms is None:
        now_ms = _now_ms()
    if not _JOBS:
        return []

    state = _read_state()
    ran: List[str] = []
    dirty = False

    for job in _JOBS:
        rec = state.setdefault(job.name, {})
        # Interval gates the check cadence (avoid per-tick gate scans).  A
        # never-checked job (key absent) always checks on first tick; using
        # key-presence rather than truthiness so a legitimate first check at
        # now_ms==0 (low clock / tests) isn't mistaken for "never checked".
        last_check_raw = rec.get("last_check_ms")
        if last_check_raw is not None and now_ms - int(last_check_raw) < job.interval_s * 1000:
            continue
        rec["last_check_ms"] = now_ms
        dirty = True
        try:
            # Off the event loop: a gate reads stores (memory organize
            # validates every memory, twice; stall report of 2026-12-06).
            should = bool(await asyncio.to_thread(job.gate))
        except Exception as e:
            logger.warning(f"⏰ system-job {job.name!r} gate failed (skip): {e}")
            continue
        if not should:
            logger.debug(f"⏰ system-job {job.name!r}: gate declined")
            continue
        try:
            logger.info(f"⏰ system-job {job.name!r}: firing")
            await job.run()
            rec["last_run_ms"] = now_ms
            rec["runs_so_far"] = int(rec.get("runs_so_far", 0)) + 1
            ran.append(job.name)
            logger.info(f"⏰ system-job {job.name!r}: completed")
        except Exception as e:
            logger.error(f"⏰ system-job {job.name!r} run failed: {e}", exc_info=True)

    if dirty:
        _write_state(state)
    return ran


# ── Built-in jobs ─────────────────────────────────────────────────────────

# Memory organize: every 6h, but only when there's something to do —
# orphans pending OR no organize in the last 24h (a freshness pass on a
# stable corpus).  Organize calls the LLM, so the gate prevents burning
# model spend clustering nothing on every idle install.
MEMORY_ORGANIZE_INTERVAL_S = 6 * 60 * 60
MEMORY_ORGANIZE_STALE_MS = 24 * 60 * 60 * 1000


def _memory_organize_gate() -> bool:
    from app.config.env_registry import ziya_env
    if not ziya_env("ZIYA_ENABLE_MEMORY"):
        return False
    # should_skip, not is_paused: once the probe wait has elapsed the run
    # goes through guarded(), which retries for real and auto-resumes.
    from app.utils.memory_pause import should_skip
    if should_skip():
        return False
    try:
        from app.storage.memory import get_memory_storage
        from app.memory import get_review_summary, load_organize_history
        store = get_memory_storage()
        review = get_review_summary(store)
        # Nothing in the store at all → nothing to organize.
        if (review.get("total_memories", 0) or 0) <= 0:
            return False
        orphans = int(review.get("orphan_count", 0) or 0)
        if orphans > 0:
            return True
        # No orphans — only run if the last organize is stale (>24h).
        history = load_organize_history()  # newest-first
        if not history:
            return True
        last_ts = int(history[0].get("timestamp", 0) or 0)
        return (_now_ms() - last_ts) > MEMORY_ORGANIZE_STALE_MS
    except Exception as e:
        logger.debug(f"memory-organize gate check failed: {e}")
        return False


async def _memory_organize_run() -> None:
    from app.memory import reorganize
    from app.utils.memory_pause import guarded
    result = await guarded("organize")(reorganize)()
    if isinstance(result, dict) and result.get("reason") == "memory_paused":
        return
    bootstrap = result.get("bootstrap", {}) if isinstance(result, dict) else {}
    cross = len(result.get("cross_links", []) or []) if isinstance(result, dict) else 0
    logger.info(
        f"⏰ system-job memory_organize: "
        f"{bootstrap.get('domains_created', 0)} domains created, "
        f"{bootstrap.get('memories_placed', 0)} placed, {cross} cross-links"
    )


# Memory lifecycle: sweep probationary proposals every 30 min, promoting
# those that earned it and archiving those that decayed.
#
# Why this exists as a JOB and not only as the extractor's post-pass call:
# run_lifecycle_pass() was reachable from exactly one place —
# memory_extractor, after a SUCCESSFUL extraction.  Every gate on
# extraction was therefore also a gate on the queue draining
# (MIN_HUMAN_TURNS unmet, an extraction exception, memory disabled on that
# server).  Since memory_propose now writes to the probationary store, a
# stalled sweep means proposals accumulate with nothing adjudicating them —
# which is precisely the never-drains bug the redirect was meant to fix,
# relocated rather than removed.
#
# The extractor call is deliberately KEPT: it is the responsive path, so a
# proposal that gains its final corroboration during a turn promotes on
# that turn instead of waiting up to 30 minutes.  This job is the floor,
# not the mechanism.
#
# Cross-process safety comes from the loop, not from this job:
# tick_system_jobs() only ever runs inside the scheduler's
# ~/.ziya/scheduler.lock, so with 10+ Ziya servers sharing a home exactly
# one sweeps.  That matters more here than for organize — ProposalsStore
# documents that it provides no cross-process coordination, so two
# concurrent sweeps could promote the same proposal twice.
MEMORY_LIFECYCLE_INTERVAL_S = 30 * 60


def _memory_lifecycle_gate() -> bool:
    from app.config.env_registry import ziya_env
    if not ziya_env("ZIYA_ENABLE_MEMORY"):
        return False
    from app.utils.memory_pause import should_skip
    if should_skip():
        return False
    try:
        from app.storage.proposals import get_proposals_store
        # Cheapest possible gate: the projection is already cached against
        # the log's mtime, so an idle install pays a stat() and nothing else.
        return len(get_proposals_store().list_open()) > 0
    except Exception as e:
        logger.debug(f"memory-lifecycle gate check failed: {e}")
        return False


async def _memory_lifecycle_run() -> None:
    from app.memory.lifecycle import run_lifecycle_pass
    from app.utils.memory_pause import guarded
    counts = await guarded("lifecycle")(run_lifecycle_pass)()
    if counts.get("reason") == "memory_paused":
        return
    logger.info(
        f"⏰ system-job memory_lifecycle: "
        f"scanned {counts.get('scanned', 0)}, "
        f"promoted {counts.get('promoted', 0)}, "
        f"archived {counts.get('archived', 0)}, "
        f"noop {counts.get('noop', 0)}"
    )


# Job directories: every job_start leaves <project>/.ziya/jobs/<id>/ and
# nothing removed them but a manual `ziya jobs gc` (637 directories in one
# project, 2026-12-19).  Same rule as the CLI: not running, older than
# ZIYA_JOBS_RETAIN_DAYS (30), not cited by the ledger.  The scheduler lock
# makes one server per home do it.
JOB_DIRS_GC_INTERVAL_S = 6 * 60 * 60


def _job_dirs_gc_gate() -> bool:
    # Declines when no known project has a jobs directory, so an install
    # that never ran a job does no work here.
    from app.utils.job_gc import _project_roots, retain_days
    return retain_days() > 0 and next(iter(_project_roots()), None) is not None


async def _job_dirs_gc_run() -> None:
    from app.utils.job_gc import collect_all
    # Directory listings, ledger reads and rmtree: off the event loop.
    r = await asyncio.to_thread(collect_all)
    logger.info(f"⏰ system-job job_dirs_gc: removed {r['removed']} across "
                f"{r['projects']} project(s); skipped {len(r['skipped'])}")


def _ensure_registered() -> None:
    """Register built-in jobs once.  Lazy so import order can't break it."""
    global _registered
    if _registered:
        return
    _registered = True
    register_system_job(SystemJob(
        name="job_dirs_gc",
        interval_s=JOB_DIRS_GC_INTERVAL_S,
        gate=_job_dirs_gc_gate,
        run=_job_dirs_gc_run,
    ))
    register_system_job(SystemJob(
        name="memory_organize",
        interval_s=MEMORY_ORGANIZE_INTERVAL_S,
        gate=_memory_organize_gate,
        run=_memory_organize_run,
    ))
    register_system_job(SystemJob(
        name="memory_lifecycle",
        interval_s=MEMORY_LIFECYCLE_INTERVAL_S,
        gate=_memory_lifecycle_gate,
        run=_memory_lifecycle_run,
    ))


def _reset_for_tests() -> None:
    """Test hook: clear the registry and re-arm lazy registration."""
    global _JOBS, _registered
    _JOBS = []
    _registered = False
