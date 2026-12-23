"""Expiry of managed job directories (``<project>/.ziya/jobs/<job_id>/``).

Every ``job_start`` leaves a directory (job.json, journal.jsonl,
status.json) and nothing removed them except a manual ``ziya jobs gc``.
On 2026-12-19 one project held 637 of them, 95 MB, back to October.  The
scheduler's system-job loop now runs :func:`collect_all` periodically
(``app/agents/system_jobs.py``, ``job_dirs_gc``), and the CLI uses
:func:`collect` too, so both remove exactly the same set.

A directory is removed when its job is not running, it started more than
``days`` ago, and no evidence-ledger observation cites its id.  The ledger
is read, never written.  If it cannot be read, nothing in that project is
removed: "unreadable" is not "uncited".
"""
from __future__ import annotations

import os
import shutil
import time
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional

from app.utils.logging_utils import logger

DEFAULT_RETAIN_DAYS = 30


def retain_days() -> int:
    """``ZIYA_JOBS_RETAIN_DAYS`` (a positive integer), else 30.  ``0`` turns
    automatic expiry off; the CLI's ``--days`` is unaffected."""
    raw = (os.environ.get("ZIYA_JOBS_RETAIN_DAYS") or "").strip()
    if raw:
        try:
            v = int(raw)
            if v >= 0:
                return v
        except ValueError:
            pass
        logger.warning(f"ZIYA_JOBS_RETAIN_DAYS={raw!r} is not a non-negative integer - ignoring")
    return DEFAULT_RETAIN_DAYS


class LedgerUnreadable(Exception):
    pass


def _job_of(obs: Any) -> Optional[str]:
    """The job id an observation records, if it is a job's exit record.
    Observations whose ``inline`` is text or a list are not job records
    (two such in this project's ledger made the CLI's gc refuse outright)."""
    res = obs.get("result") if isinstance(obs, dict) else None
    inline = res.get("inline") if isinstance(res, dict) else None
    jid = inline.get("job_id") if isinstance(inline, dict) else None
    return jid if isinstance(jid, str) and jid else None


def _cited_job_ids(ledger_roots: Iterable[str]) -> set:
    """Jobs a ledger CLAIM derives from.

    Every job exit records an observation of its own (command, exit code,
    output hashes), so "has an observation" pinned every job: 620 of the
    637 directories found on 2026-12-19.  The observation stays in the
    ledger when the directory goes and still answers what ran and how it
    ended; what the directory adds is the raw output, which matters only
    where a reported number was derived from that run.  So a job is kept
    when a claim's derivation cites its observation.
    """
    try:
        from app.utils.evidence.store import ledger_for
        cited = set()
        # A job's exit observation goes to its ``dataset_root`` (a Task
        # Card's root, inside a run), which need not be the project.
        for root in dict.fromkeys(ledger_roots):
            led = ledger_for(root)
            by_obs = {}
            for rec in led.read("observation"):
                jid = _job_of(rec)
                if jid and rec.get("id"):
                    by_obs[rec["id"]] = jid
            for claim in led.read("claim"):
                deriv = claim.get("derivation") if isinstance(claim, dict) else None
                for oid in (deriv.get("obs_ids") or []) if isinstance(deriv, dict) else []:
                    if oid in by_obs:
                        cited.add(by_obs[oid])
        return cited
    except Exception as e:  # noqa: BLE001 -- any failure means "do not delete"
        raise LedgerUnreadable(str(e)) from None


def collect(project_root: str, days: int, *, dry_run: bool = False,
            mgr: Any = None, now: Optional[float] = None) -> Dict[str, Any]:
    """Remove expired job directories of one project.

    Returns ``{"removed": [job ids], "kept": n}``.  Raises
    ``LedgerUnreadable`` (nothing removed) when the ledger cannot be read.
    The jobs are also dropped from ``mgr`` (the server's manager by
    default), so a listing does not report directories that are gone.
    """
    from app.jobs.manager import _jobs_root, get_job_manager
    mgr = mgr or get_job_manager()
    root = os.path.realpath(project_root)
    if not _jobs_root(root).is_dir():
        return {"removed": [], "kept": 0}
    mgr.scan(root)
    with mgr._lock:
        roots = [root] + [j.meta.get("dataset_root") for j in mgr._jobs.values()
                          if j.root_real == root and j.meta.get("dataset_root")]
    cited = _cited_job_ids(roots)
    cutoff = (time.time() if now is None else now) - days * 86400
    removed: List[str] = []
    kept = 0
    for st in mgr.list(root):
        jid = st["job_id"]
        started = st.get("started_at")
        old = isinstance(started, (int, float)) and started < cutoff
        if st.get("state") == "running" or not old or jid in cited:
            kept += 1
            continue
        removed.append(jid)
        if dry_run:
            continue
        shutil.rmtree(_jobs_root(root) / jid, ignore_errors=True)
        with mgr._lock:
            mgr._jobs.pop(jid, None)
    return {"removed": removed, "kept": kept}


def _project_roots() -> Iterable[str]:
    from app.storage.projects import ProjectStorage
    from app.utils.paths import get_ziya_home
    seen = set()
    for p in ProjectStorage(get_ziya_home()).list():
        path = getattr(p, "path", None)
        if not path:
            continue
        real = os.path.realpath(path)
        if real not in seen and Path(real, ".ziya", "jobs").is_dir():
            seen.add(real)
            yield real


def collect_all(days: Optional[int] = None) -> Dict[str, Any]:
    """:func:`collect` over every known project.  One project's failure
    does not stop the others."""
    days = retain_days() if days is None else days
    out: Dict[str, Any] = {"removed": 0, "projects": 0, "skipped": []}
    if days <= 0:
        return out
    for root in _project_roots():
        try:
            r = collect(root, days)
        except LedgerUnreadable as e:
            out["skipped"].append(root)
            logger.warning(f"job gc: {root}: evidence ledger unreadable, nothing removed ({e})")
            continue
        except Exception as e:  # noqa: BLE001
            out["skipped"].append(root)
            logger.warning(f"job gc: {root}: {e}")
            continue
        out["projects"] += 1
        out["removed"] += len(r["removed"])
        if r["removed"]:
            logger.info(f"🗑️  job gc: {root}: removed {len(r['removed'])} job directories "
                        f"older than {days}d, kept {r['kept']}")
    return out
