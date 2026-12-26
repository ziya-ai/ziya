"""Task Card runs a server restart held are resumed when the server is back.

A run is driven by a coroutine of the server process.  When the process
ends mid-run, the next server start finds the record still ``running`` and
marks it ``held`` for ``server_restart`` (``TaskRunStorage.
reconcile_stale_runs``).  Until this module only two things continued a
held run: a person pressing *Resume from here*, and the scheduler, for its
own fires (``launch_context == "headless"``).  A run a model started with
``task_card_launch`` from a spawned conversation is neither: it is stamped
``interactive`` and nobody is at its tile.  The tree's supervisor carried
its conversations on after the restart and their runs stayed held.

``start(held)`` takes what the reconciler reports and, in the background,
resumes each run with the plan the resume-from-block endpoint uses
(app/utils/resume_plan.py): finished blocks replay their recorded
artifacts, banked iterations and parallel branches are kept, and the block
the hold names runs again.  The new run joins the held run's lineage and
is bound to the same conversation at the same anchor.

Not resumed, and left held for a person:

  a scheduled fire (headless)            the scheduler continues its own
  a run that was paused                  a person paused it
  a run already continued by hand
  a run whose last write is older than   what it worked on may have moved on
  RESUME_WINDOW_S
  a run whose lineage a restart ended    a run that takes the server down is
  MAX_RESTART_RESUMES times in a row     not started a fourth time
  a run with no card snapshot, or one    as the endpoint refuses it
  the launch refuses

While the model endpoint's credential does not check out nothing is
launched: a resumed run would be held again by the launch preflight before
any block ran, and resuming *that* run replays nothing.  The check is
repeated every RETRY_S until the window closes.

``is_pending(run_id)`` is true from ``start`` until the run has been
resumed or given up on.  The spawn supervisor reads it
(``spawn_supervisor._work_sync``) so the conversation that launched the run
is not told its run ended while the resume is on its way.

``ZIYA_RESUME_RUNS_AFTER_RESTART=0`` switches this off.
"""
from __future__ import annotations

import asyncio
import os
import time
from typing import Any, Dict, Iterable, Optional

from ..utils.logging_utils import logger

MAX_RESTART_RESUMES = 3
RESUME_WINDOW_S = 24 * 3600
RETRY_S = 60.0
# Longest wait for the MCP servers before launching: a run started in the
# first seconds of a server would not have their tools.
MCP_WAIT_S = 60.0

# run id -> {run_id, project_id, was, last_active_ms}
_pending: Dict[str, Dict[str, Any]] = {}
_task: Optional["asyncio.Task[None]"] = None


def enabled() -> bool:
    return os.environ.get("ZIYA_RESUME_RUNS_AFTER_RESTART", "1").strip().lower() not in (
        "0", "false", "no", "off")


def is_pending(run_id: Optional[str]) -> bool:
    """True while ``run_id`` is a restart-held run waiting to be resumed."""
    return bool(run_id) and run_id in _pending


def _now_ms() -> int:
    return int(time.time() * 1000)


def _expired(entry: Dict[str, Any], now_ms: int) -> bool:
    last = entry.get("last_active_ms") or now_ms
    return (now_ms - int(last)) / 1000.0 > RESUME_WINDOW_S


def start(held: Iterable[Dict[str, Any]]) -> Optional["asyncio.Task[None]"]:
    """Queue the runs the reconciler held and resume them in the background.

    ``held``: ``{run_id, project_id, was, last_active_ms}`` each.  Needs a
    running loop.  Returns the task, or None when there is nothing to do.
    """
    global _task
    if not enabled():
        return None
    now = _now_ms()
    for h in held:
        rid, pid = h.get("run_id"), h.get("project_id")
        if not rid or not pid:
            continue
        if h.get("was") not in ("running", "queued"):
            continue                       # paused: a person's to continue
        if _expired(h, now):
            logger.info(f"▶️ Run {rid[:8]} was held by a restart more than a day after "
                        "its last write; left for a person")
            continue
        _pending[rid] = dict(h)
    if not _pending:
        return None
    if _task is None or _task.done():
        _task = asyncio.get_running_loop().create_task(
            _run(), name="ziya-task-run-restart-resume")
    return _task


async def _wait_for_mcp() -> None:
    try:
        from ..config.env_registry import ziya_env
        if not ziya_env("ZIYA_ENABLE_MCP"):
            return
    except Exception:  # noqa: BLE001 -- cannot tell: wait for the manager below
        pass
    try:
        from ..mcp.manager import get_mcp_manager
        manager = get_mcp_manager()
    except Exception:  # noqa: BLE001
        return
    deadline = time.monotonic() + MCP_WAIT_S
    while not getattr(manager, "is_initialized", True) and time.monotonic() < deadline:
        await asyncio.sleep(0.5)


async def _credential_ok() -> bool:
    try:
        from ..utils.credential_preflight import check_endpoint_async
        ok, _why = await check_endpoint_async()
        return bool(ok)
    except Exception as e:  # noqa: BLE001 -- "cannot verify" is not "invalid"
        logger.debug(f"restart resume: credential check skipped: {e}")
        return True


async def _run() -> None:
    try:
        await _wait_for_mcp()
        while _pending:
            now = _now_ms()
            for rid in [r for r, h in _pending.items() if _expired(h, now)]:
                _pending.pop(rid, None)
                logger.warning(f"▶️ Run {rid[:8]}: credentials stayed invalid for the "
                               "whole resume window; left held for a person")
            if not _pending:
                break
            if await _credential_ok():
                for rid in list(_pending):
                    try:
                        await resume_one(_pending[rid])
                    except Exception as e:  # noqa: BLE001 -- one run never stops the rest
                        logger.warning(f"▶️ Run {rid[:8]} could not be resumed after "
                                       f"the restart: {e!r}; left held")
                    finally:
                        _pending.pop(rid, None)
                break
            await asyncio.sleep(RETRY_S)
    finally:
        _pending.clear()


def _why_not(storage: Any, run: Any) -> Optional[str]:
    """Why ``run`` is left for a person; None when it is to be resumed.
    Reads run records; run off the loop."""
    if run is None:
        return "its record is gone"
    if run.status != "held" or run.held_reason != "server_restart":
        return f"it is no longer held by the restart (status {run.status})"
    if getattr(run, "launch_context", "interactive") == "headless":
        return "it is a scheduled fire, which the scheduler continues"
    if not (run.card_snapshot or {}).get("root"):
        return "it has no card snapshot"
    ended, cur = 1, run
    while cur.parent_run_id and ended < MAX_RESTART_RESUMES:
        parent = storage.get(cur.parent_run_id)
        if parent is None or parent.held_reason != "server_restart":
            break
        ended, cur = ended + 1, parent
    if ended >= MAX_RESTART_RESUMES:
        return (f"a restart ended {ended} attempts of it in a row "
                f"(limit {MAX_RESTART_RESUMES})")
    if any(r.parent_run_id == run.id for r in storage.list(run.card_id)):
        return "it was already continued"
    return None


async def resume_one(entry: Dict[str, Any]) -> Optional[str]:
    """Resume one restart-held run.  Returns the new run's id, or None when
    the run is left held (the reason is logged)."""
    from fastapi import HTTPException
    from ..api.task_cards import _launch_run_for_card
    from ..storage.task_runs import TaskRunStorage
    from ..utils import resume_plan
    from ..utils.paths import get_project_dir

    rid, pid = entry["run_id"], entry["project_id"]
    storage = TaskRunStorage(get_project_dir(pid))
    run = await asyncio.to_thread(storage.get, rid)
    why = await asyncio.to_thread(_why_not, storage, run)
    if why:
        logger.info(f"▶️ Run {rid[:8]} not resumed after the restart: {why}")
        return None
    # A run held before any block started names no block: start at the root.
    block_id = run.held_at_block_id or ((run.card_snapshot or {}).get("root") or {}).get("id")
    if not block_id:
        logger.info(f"▶️ Run {rid[:8]} not resumed after the restart: no block to resume at")
        return None
    try:
        plan = await asyncio.to_thread(resume_plan.plan_resume, run, storage, block_id, "retry")
        new = await _launch_run_for_card(project_id=pid, **plan)
    except (resume_plan.ResumePlanError, HTTPException) as e:
        logger.warning(f"▶️ Run {rid[:8]} cannot be resumed after the restart "
                       f"({getattr(e, 'detail', e)}); left held for a person")
        return None
    logger.info(f"▶️ Run {rid[:8]} was held by a server restart; resumed at {block_id} "
                f"as run {new.id[:8]} (attempt {new.attempt})")
    chat_id = run.source_conversation_id
    if chat_id:
        # As the resume-from-block endpoint does: without a binding the new
        # run has no tile, and the conversation that launched the held run
        # (and the supervisor watching it) cannot see it.
        try:
            from ..api.task_runs import _source_anchor
            from ..storage.task_bindings import TaskBindingStorage
            anchor = await asyncio.to_thread(_source_anchor, pid, chat_id, rid)
            await asyncio.to_thread(
                lambda: TaskBindingStorage(get_project_dir(pid)).create(
                    chat_id=chat_id, card_id=run.card_id, run_id=new.id,
                    anchor_message_id=anchor))
        except Exception as e:  # noqa: BLE001 -- the run is already going
            logger.warning(f"▶️ Run {new.id[:8]}: binding to chat {chat_id[:8]} failed: {e}")
    return new.id


def reset_for_tests() -> None:
    global _task
    if _task is not None and not _task.done():
        _task.cancel()
    _task = None
    _pending.clear()
