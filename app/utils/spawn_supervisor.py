"""Supervisor for trees of ``chat_spawn(report=true)`` conversations
(design/spawn-supervisor.md).

The join (app/utils/spawn_join.py) records which children a parent is
waiting on.  This module is what keeps such a tree moving with nobody
watching.  One function, ``run_pass``, looks at every supervised tree and
acts on what it finds:

  a turn that produced no frame for HUNG_S     cancelled; then as "died"
  and is not held in a tool call
  a child whose turn ended in error, was       restarted with a notice
  interrupted, or never started
  a child whose turn completed without a       reminded to report
  report
  a node whose turn ended while a job or       left alone while that work
  Task Card run it started is still going      runs; resumed with the result
                                               when it ends
  a child stopped by a person, out of          failed, with the reason; its
  context with no continuation, or over        parent's join notice says why
  its budget of MAX_POKES
  a node whose turn died because the model     probed at INFRA_PROBE_S,
  service was unreachable (an expired          doubling to INFRA_PROBE_MAX_S,
  credential, a dropped network, throttling)   with no attempt counted, for
                                               as long as the outage lasts
  nodes waiting out an expired credential      all restarted in the pass that
  once the credential is valid again           finds it valid (checked every
                                               AUTH_CHECK_S), or when asked
                                               (``resume_outage``)
  a node whose server-started turn was         resumed at once after the
  running when the server was stopped          restart, nothing counted; a
  (``note_shutdown``)                          conversation in no tree is
                                               held as a tree of one
  a child created over the running cap         left queued; started when a
  (chat_spawn: "queued")                       running turn ends
  a parent whose children have all reported    resumed (the join's wake); a
  or been given up on                          wake that raises is retried
  a child that has reported and is still       not waited on; followed until
  working, or whose turn was cut off after     its turn ends cleanly, and
  its report                                   restarted if it was cut off
  a node that was handed off, by a person      its continuation takes its
  or by the harness                            place (``replace``)
  a root whose run has ended                   one completion check against
                                               the request, then closed

Four things call it: a turn of a node ending (``note_turn_end``, from the
relay), the sweep loop every SWEEP_S, server start (``start``), and
``adopt`` for a tree that was spawned before supervision existed.

A tree lives in the server process that spawned it: its turns, its joins
and this module's state are in that process's memory.  The state is also
written to ``<ZIYA_HOME>/supervisor/<root>.json`` with the owning pid, so
after a restart, or when the owning process is gone, another server claims
the tree and carries on.  ``<root>.jsonl`` beside it is the action log.
"""
from __future__ import annotations

import asyncio
import contextvars
import json
import os
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Awaitable, Callable, Dict, List, Optional, Set, Tuple

from app.utils.logging_utils import logger

SWEEP_S = 60.0
HUNG_S = 600.0
MAX_POKES = 3
# Seconds a node must have been seen ended before poke 1, 2, 3.
DIED_DELAYS = (60.0, 300.0, 900.0)
NUDGE_DELAYS = (0.0, 300.0, 900.0)
MAX_WAKES = 5
# Times one node is resumed because background work it started has ended.
MAX_WORK_RESUMES = 10
# Task Card run statuses that end without anyone acting.  ``paused`` and
# ``awaiting_input`` wait on a person, so they do not count as work in
# progress in a run nobody is watching.
_LIVE_RUN = ("queued", "running")
WAKE_DELAYS = (60.0, 300.0, 900.0, 900.0)
# A node whose turn died of an outage is probed, not restarted: a turn is
# started after this long, doubling per failed probe up to the cap, and no
# restart is counted.  The same shape as app/utils/memory_pause.py.  Before
# this a twenty-minute credential lapse spent every node's three restarts
# and the root's five wakes, and closed the tree (reported 2026-11-30).
# The schedule is app/utils/fault_kinds.py's, shared with memory pause.
from app.utils import fault_kinds as _fault_kinds  # noqa: E402
INFRA_PROBE_S = float(_fault_kinds.PROBE_BASE_S)
INFRA_PROBE_MAX_S = float(_fault_kinds.PROBE_MAX_S)
# A tree in which a turn died of an outage is "in outage" for this long after
# the last such death.  Within it, a turn that died with no error text (cut
# off in mid-stream, which is how a closed connection most often leaves a
# record: the client-side error is never saved) is read as the same outage
# and probed with no restart counted; and one node per tree is probed per
# pass, so the service is tested by one turn, not by every dead node at
# once.  Reported 2026-12-01: a four-hour endpoint and credential fault cost
# an unattended tree twenty children, each given up after three restarts
# made within the fault, in batches issued within one second.
OUTAGE_WINDOW_S = 1800.0
# A tree with nodes waiting out an expired credential has the credential
# checked (one STS call) at most this often by the passes the server runs.
# When it is valid, every waiting node is restarted in that pass rather than
# each at its own probe time, and for RELEASE_S after that a node of the tree
# seen dead of the same lapse is restarted at once, one time: a node whose
# restart dies of an outage again waits out its probe delay.  Before that
# limit 30 passes a second apart restarted one still-failing node 30 times.
# A tree whose restarts died of the credential again within RELEASE_S is not
# released again by the passes until a turn of it has run (the check passed
# and the turns failed, so the check does not predict them); a person still
# can.  While the check finds the credential invalid, one node of the tree
# is probed per INFRA_PROBE_MAX_S, not each node on its own schedule: no
# probe can succeed, and each one adds a notice and a failed turn to a
# record.  Reported 2026-12-01: the
# credential was renewed at 22:57:11; one node happened to be due 36 s later,
# the other waited out the rest of a ten-minute probe delay although the
# first probe had already shown the service was back.  After a long lapse
# that delay is an hour per node.
AUTH_CHECK_S = 60.0
AUTH_CHECK_TIMEOUT_S = 30.0
RELEASE_S = 600.0
# Cancel reason for a child a person retires through chat_supervise; the
# turn writer records it as "stopped", which is terminal, and the node is
# failed here before that, so it is never restarted.
RETIRE_REASON = "supervisor_retired"
HUNG_REASON = "supervisor_hung"
# Cancel reasons for "pause all children" and "stop all children".  The
# turn writer records a paused turn as "interrupted" (it is carried on
# when the pause is lifted) and a stopped one as "stopped".
PAUSE_REASON = "supervisor_paused"
STOP_REASON = "supervisor_stopped"
NOTICE_PREFIX = "[Ziya supervisor"
NOTICE_TITLE = "Ziya supervisor"
NOTICE_FLAG = "supervisor"
LOG_RETENTION_S = 30 * 86400.0
_TERMINAL = ("gone", "stopped", "overflow")
# Causes whose restart is not counted against MAX_POKES or in the run's
# retried total: the model service was down, or the server was stopped.
_UNCOUNTED = ("infra", "shutdown", "paused")
# What a turn cut off by a server stop leaves as the record's last word:
# the writer's closing save, its last checkpoint, or nothing at all.
_HALTED_STATUSES = ("interrupted", "streaming", "unanswered")
_HUMAN = ("human", "user")
_ASSISTANT = ("assistant", "ai")


@dataclass
class _Root:
    root_id: str
    opened_at: float = field(default_factory=time.time)
    pokes: int = 0
    probes: int = 0                # outage probes (see INFRA_PROBE_S)
    since: Optional[float] = None
    last_cause: str = ""
    busy: List[str] = field(default_factory=list)
    resumes: int = 0
    resumed: bool = False          # its join has been woken at least once
    checked: bool = False          # the completion check has run
    retried: int = 0               # pokes made anywhere in the tree
    failed: List[Dict[str, str]] = field(default_factory=list)
    # The outage the tree last saw (see OUTAGE_WINDOW_S): when, what kind,
    # and whether the root's record has been told about this episode.
    outage_at: Optional[float] = None
    outage_kind: str = ""
    outage_told: bool = False
    # A node of the tree died of an expired credential and none has been
    # released since: the passes check the credential (AUTH_CHECK_S).
    auth_wait: bool = False
    # Id of the root's turn that was running when the server was stopped
    # (note_shutdown): resumed at once after the restart, nothing counted.
    halted: str = ""
    # Not a spawn tree: one conversation whose server-started turn was
    # running when the server was stopped, held here only to be resumed.
    # No completion check, and no closing note unless a restart was needed.
    lone: bool = False
    # Held by "pause children" (pause_children): not followed until the
    # pause is lifted.  ``pause_cut``: the pause cancelled its running turn,
    # which is carried on when the pause is lifted.  Set on a conversation
    # no tree was waiting on, which the pause holds as a tree of one.
    paused: bool = False
    pause_cut: bool = False
    # Children whose parent was resumed with their report in hand while
    # they were still working: id -> the join's _Child.  Followed until the
    # turn ends cleanly; the tree stays open meanwhile.
    aftercare: Dict[str, Any] = field(default_factory=dict)
    # Per-parent batches after the early join wake. Posts accumulate here;
    # one follow-up wake consumes them once all of that parent's children settle.
    addenda: Dict[str, Dict[str, Any]] = field(default_factory=dict)


_roots: Dict[str, _Root] = {}
# Nodes whose handoff could not be followed; not tried again.
_not_followed: Set[str] = set()
# Nodes already checked for reports left in the segments they continue.
_reports_checked: Set[str] = set()
_auto = False                      # turn ends and the sweep run passes
_loop_task: Optional["asyncio.Task[None]"] = None
# The loop the sweep runs on, for callers on other threads
# (on_handoff_committed, from a sync route).
_loop: Optional[asyncio.AbstractEventLoop] = None
_pass_task: Optional["asyncio.Task[None]"] = None
_pass_again = False
_pass_lock: Optional[asyncio.Lock] = None
# root id -> the time until which its outage waits are lifted (RELEASE_S).
_released: Dict[str, float] = {}
# root id -> when its credential was last checked by a pass.
_auth_checked: Dict[str, float] = {}
# root id -> the nodes restarted without a wait under its current release.
_release_probed: Dict[str, Set[str]] = {}
# Trees in which a node restarted by a release died of the credential again
# while the release lasted.  The passes do not release them (see RELEASE_S).
_release_refuted: Set[str] = set()
# Trees whose credential the last check by a pass found invalid, and when a
# node of each tree was last probed.
_auth_bad: Set[str] = set()
_tree_probed_at: Dict[str, float] = {}
# The credential check in flight, if any (``_default_verify``).
_verify_fut: Optional["asyncio.Future[Tuple[bool, str]]"] = None


def _reset_for_tests() -> None:
    global _auto, _loop_task, _loop, _pass_task, _pass_again, _pass_lock, _verify_fut
    _verify_fut = None
    _roots.clear()
    _not_followed.clear()
    _reports_checked.clear()
    _released.clear()
    _auth_checked.clear()
    _release_probed.clear()
    _release_refuted.clear()
    _auth_bad.clear()
    _tree_probed_at.clear()
    _auto = False
    for task in (_loop_task, _pass_task):
        if task is not None and not task.done():
            task.cancel()
    _loop_task = _pass_task = None
    _loop = None
    _pass_again = False
    _pass_lock = None


def enabled() -> bool:
    """ZIYA_SPAWN_SUPERVISOR=0 turns the follow-up off: nothing is
    restarted, reminded or cancelled, and a child that ended without a
    report is settled at once, as before this module existed."""
    return os.environ.get("ZIYA_SPAWN_SUPERVISOR", "").strip().lower() not in (
        "0", "false", "off", "no")


# ── state on disk ─────────────────────────────────────────────────────────

def _dir() -> Path:
    from app.utils.paths import get_ziya_home
    d = get_ziya_home() / "supervisor"
    d.mkdir(parents=True, exist_ok=True)
    return d


def _state_path(root_id: str) -> Path:
    from app.storage.base import contained_path
    return contained_path(_dir(), f"{root_id}.json")


def _log_path(root_id: str) -> Path:
    from app.storage.base import contained_path
    return contained_path(_dir(), f"{root_id}.jsonl")


def _owner() -> Dict[str, Any]:
    from app.agents import chat_turn_relay
    return {"pid": os.getpid(), "boot": chat_turn_relay._BOOT_ID}


def _serialize(root_id: str) -> Dict[str, Any]:
    from app.utils import spawn_join as sj
    root = _roots.get(root_id) or _Root(root_id)
    joins = []
    for join in sj._joins.values():
        if join.root_id != root_id:
            continue
        joins.append({
            "parent": join.parent_id, "wakes": join.wakes,
            "nextWakeAt": join.next_wake_at, "mode": join.mode,
            "children": [{
                "id": cid, "title": c.title, "started": c.started,
                "queued": c.queued, "reported": c.reported, "error": c.error, "pokes": c.pokes,
                "probes": c.probes, "since": c.since, "lastCause": c.last_cause,
                "failed": c.failed, "reason": c.reason,
                "busy": list(c.busy), "resumes": c.resumes,
                "after": c.after, "halted": c.halted,
                "paused": c.paused, "pauseCut": c.pause_cut,
            } for cid, c in join.children.items()],
        })
    return {
        "root": root_id, "owner": _owner(), "savedAt": time.time(),
        "rootState": {
            "openedAt": root.opened_at, "pokes": root.pokes, "probes": root.probes,
            "since": root.since, "lastCause": root.last_cause, "resumed": root.resumed,
            "busy": list(root.busy), "resumes": root.resumes,
            "checked": root.checked, "retried": root.retried, "failed": root.failed,
            "outageAt": root.outage_at, "outageKind": root.outage_kind,
            "outageTold": root.outage_told, "authWait": root.auth_wait,
            "halted": root.halted, "lone": root.lone,
            "paused": root.paused, "pauseCut": root.pause_cut,
            "addenda": root.addenda,
            "aftercare": [{
                "id": cid, "title": c.title, "pokes": c.pokes, "probes": c.probes,
                "since": c.since, "lastCause": c.last_cause, "busy": list(c.busy),
                "resumes": c.resumes, "after": c.after, "halted": c.halted,
                "paused": c.paused, "pauseCut": c.pause_cut,
            } for cid, c in root.aftercare.items()],
        },
        "joins": joins,
        # Who took over whose place (replace, automatic handoff), so a
        # report addressed to the old conversation still finds the tree.
        "aliases": {old: new for old, new in sj._aliases.items()
                    if sj.root_of(sj._current(old)) == root_id},
    }


def save(root_id: Optional[str]) -> None:
    """Write one tree's state.  Never raises."""
    if not root_id or root_id not in _roots:
        return
    try:
        from app.agents import chat_turn_store
        chat_turn_store._write(_state_path(root_id), _serialize(root_id))
    except Exception as exc:  # noqa: BLE001 -- the tree carries on in memory
        logger.warning(f"🧭 SUPERVISOR: could not save {root_id[:8]}: {exc!r}")


def _log(root_id: Optional[str], action: str, **fields: Any) -> None:
    """One line per action.  Ids and counts only, so it is not encrypted."""
    if not root_id:
        return
    if fields.get("node"):
        # The tree status's activity time (app/utils/spawn_digest.py).
        from app.utils import spawn_digest
        spawn_digest.note_activity(str(fields["node"]))
    try:
        line = json.dumps({"at": int(time.time() * 1000), "action": action, **fields},
                          ensure_ascii=False, default=str)
        with open(_log_path(root_id), "a", encoding="utf-8") as fh:
            fh.write(line + "\n")
    except Exception as exc:  # noqa: BLE001
        logger.debug(f"🧭 SUPERVISOR: log write failed: {exc!r}")
    logger.info(f"🧭 SUPERVISOR: {root_id[:8]} {action} "
                + " ".join(f"{k}={str(v)[:60]}" for k, v in fields.items()))


def _restore(state: Dict[str, Any]) -> None:
    from collections import OrderedDict
    from app.utils import spawn_join as sj
    root_id = state["root"]
    rs = state.get("rootState") or {}
    _roots[root_id] = _Root(
        root_id, opened_at=float(rs.get("openedAt") or time.time()),
        pokes=int(rs.get("pokes") or 0), probes=int(rs.get("probes") or 0), since=rs.get("since"),
        last_cause=str(rs.get("lastCause") or ""), resumed=bool(rs.get("resumed")),
        busy=[str(b) for b in (rs.get("busy") or [])], resumes=int(rs.get("resumes") or 0),
        checked=bool(rs.get("checked")), retried=int(rs.get("retried") or 0),
        failed=[f for f in (rs.get("failed") or []) if isinstance(f, dict)],
        outage_at=rs.get("outageAt"), outage_kind=str(rs.get("outageKind") or ""),
        outage_told=bool(rs.get("outageTold")), auth_wait=bool(rs.get("authWait")),
        halted=str(rs.get("halted") or ""), lone=bool(rs.get("lone")),
        paused=bool(rs.get("paused")), pause_cut=bool(rs.get("pauseCut")))
    _roots[root_id].addenda = {
        str(pid): dict(batch) for pid, batch in (rs.get("addenda") or {}).items()
        if isinstance(batch, dict)}
    for c in rs.get("aftercare") or []:
        if isinstance(c, dict) and c.get("id"):
            _roots[root_id].aftercare[str(c["id"])] = sj._Child(
                title=c.get("title") or "untitled", reported=True,
                pokes=int(c.get("pokes") or 0), probes=int(c.get("probes") or 0),
                since=c.get("since"), last_cause=str(c.get("lastCause") or ""),
                busy=[str(b) for b in (c.get("busy") or [])],
                resumes=int(c.get("resumes") or 0), after=str(c.get("after") or "open"),
                halted=str(c.get("halted") or ""),
                paused=bool(c.get("paused")), pause_cut=bool(c.get("pauseCut")))
    for old, new in (state.get("aliases") or {}).items():
        sj._aliases.setdefault(str(old), str(new))
    for j in state.get("joins") or []:
        parent = j.get("parent")
        if not parent or parent in sj._joins:
            continue
        children: "OrderedDict[str, Any]" = OrderedDict()
        for c in j.get("children") or []:
            if not c.get("id"):
                continue
            children[c["id"]] = sj._Child(
                title=c.get("title") or "untitled", started=bool(c.get("started", True)),
                reported=bool(c.get("reported")), error=str(c.get("error") or ""),
                pokes=int(c.get("pokes") or 0), probes=int(c.get("probes") or 0),
                since=c.get("since"), last_cause=str(c.get("lastCause") or ""),
                failed=bool(c.get("failed")), reason=str(c.get("reason") or ""),
                busy=[str(b) for b in (c.get("busy") or [])],
                resumes=int(c.get("resumes") or 0),
                # A file from before ``after`` existed: a child that had
                # reported then is not looked at again.
                after=str(c.get("after", "done" if c.get("reported") else "")),
                halted=str(c.get("halted") or ""),
                paused=bool(c.get("paused")), pause_cut=bool(c.get("pauseCut")))
        sj._joins[parent] = sj._Join(
            parent, children, root_id=root_id, wakes=int(j.get("wakes") or 0),
            next_wake_at=float(j.get("nextWakeAt") or 0.0),
            mode=j.get("mode") if isinstance(j.get("mode"), dict) else None)
        # The start queue is in memory and went with the old process: a
        # child that was queued comes back as never started and is
        # restarted, under the same running cap.
        from app.utils import chat_spawn
        chat_spawn.restore_tree(
            root_id, list(children),
            exhaustive=(sj._joins[parent].mode or {}).get("rigor") == "exhaustive")


def _claim_disk(known: Set[str]) -> List[Dict[str, Any]]:
    """The trees on disk whose owning process is gone, now owned by this
    one.  Sync; run off the loop."""
    from filelock import FileLock, Timeout
    from app.agents import chat_turn_store
    from app.utils.server_turn import _pid_alive
    claimed: List[Dict[str, Any]] = []
    try:
        entries = list(_dir().iterdir())
    except OSError:
        return claimed
    now = time.time()
    for p in entries:
        if p.suffix == ".jsonl":
            try:
                if now - p.stat().st_mtime > LOG_RETENTION_S and not p.with_suffix(".json").exists():
                    p.unlink(missing_ok=True)
            except OSError:
                pass
            continue
        if p.suffix != ".json" or p.stem in known:
            continue
        try:
            with FileLock(str(p) + ".lock", timeout=2):
                rec = chat_turn_store._read(p)
                if not isinstance(rec, dict) or rec.get("root") != p.stem:
                    continue
                if _pid_alive((rec.get("owner") or {}).get("pid")):
                    continue               # another live server has it
                rec["owner"] = _owner()
                chat_turn_store._write(p, rec)
                claimed.append(rec)
        except Timeout:
            continue
        except Exception as exc:  # noqa: BLE001 -- one bad file must not stop the rest
            logger.warning(f"🧭 SUPERVISOR: could not claim {p.name}: {exc!r}")
    return claimed


async def claim_orphans() -> List[str]:
    """Take over the trees whose owning server is gone.  Returns their roots."""
    claimed = await asyncio.to_thread(_claim_disk, set(_roots))
    out = []
    for rec in claimed:
        if rec["root"] in _roots:
            continue
        _restore(rec)
        out.append(rec["root"])
        _log(rec["root"], "claimed", joins=len(rec.get("joins") or []))
    return out


# ── hooks from the join ───────────────────────────────────────────────────

def on_register(join: Any, watch: bool = True) -> None:
    root = _roots.setdefault(join.root_id, _Root(join.root_id))
    if root.lone:
        # A conversation held only to be resumed has spawned reporting
        # children: from here it is a tree like any other.
        root.lone, root.checked, root.resumed = False, False, False
    save(join.root_id)
    if watch:
        ensure_loop()


def on_change(root_id: Optional[str]) -> None:
    save(root_id)


def on_addendum(source_id: str, target_id: str) -> None:
    """Called only after a peer post is saved. Initial reports have no batch."""
    for root in _roots.values():
        batch = root.addenda.get(target_id)
        if batch is not None and source_id in batch["children"]:
            batch["posts"] += 1
            save(root.root_id)
            if _auto:
                request_pass()
            return


def on_transfer(old_id: str, new_id: str) -> None:
    """An automatic handoff: ``new_id`` took over ``old_id``'s role.  The
    join has already renamed it; a root is renamed here."""
    from app.utils import spawn_join as sj
    root = _roots.pop(old_id, None)
    if root is not None:
        root.root_id = new_id
        _roots[new_id] = root
        try:
            _state_path(old_id).unlink(missing_ok=True)
        except OSError:
            pass
        _log(new_id, "root_transferred", source=old_id)
    for rt in _roots.values():
        batch = rt.addenda.pop(old_id, None)
        if batch is not None:
            rt.addenda[new_id] = batch
        for batch in rt.addenda.values():
            batch["children"] = [new_id if cid == old_id else cid
                                 for cid in batch["children"]]
        save(rt.root_id)
    save(sj.root_of(new_id))


# ── what a node's record says ─────────────────────────────────────────────

def _outcome_sync(conversation_id: str) -> Dict[str, Any]:
    from app.agents import chat_turn_store
    from app.utils import chat_spawn
    from app.utils.server_turn import _pid_alive
    rec = chat_turn_store.load_status(conversation_id)
    if rec and rec.get("active") and _pid_alive(rec.get("pid")):
        return {"status": "running", "error": "", "elsewhere": True}
    loaded = chat_spawn._load(conversation_id)
    if loaded is None:
        return {"status": "missing", "error": ""}
    messages = [m for m in (loaded[1].get("messages") or []) if isinstance(m, dict)]
    last_human = max((i for i, m in enumerate(messages) if m.get("role") in _HUMAN), default=-1)
    last_ai = max((i for i, m in enumerate(messages) if m.get("role") in _ASSISTANT), default=-1)
    if last_ai < 0 or last_ai < last_human:
        return {"status": "unanswered", "error": ""}
    msg = messages[last_ai]
    turn = msg.get("serverTurn")
    return {"status": str(msg.get("turnStatus") or "complete"),
            "error": str(msg.get("turnError") or "")[:300],
            # Which turn wrote it, for a node halted by a server stop.
            "turnId": str(turn.get("turnId") or "") if isinstance(turn, dict) else ""}


async def _default_outcome(conversation_id: str) -> Dict[str, Any]:
    return await asyncio.to_thread(_outcome_sync, conversation_id)


def classify(outcome: Dict[str, Any]) -> Tuple[str, str]:
    """``(cause, reason)``.  Causes: gone, stopped, overflow (terminal),
    complete, infra (the model service was unreachable: probed, no attempt
    counted), died."""
    status = outcome.get("status")
    if status == "missing":
        return "gone", "its record was not found"
    if status == "stopped":
        return "stopped", "stopped by the user"
    if status == "complete":
        return "complete", ""
    error = outcome.get("error") or ""
    if error:
        from app.utils.context_debug import is_context_overflow_error
        from app.utils.infra_errors import infra_kind_text
        if is_context_overflow_error(error):
            return "overflow", "ran out of context and could not be continued automatically"
        kind = infra_kind_text(error)
        if kind:
            return "infra", kind.replace("_", " ")
    return "died", ""


def probe_wait_s(probes: int) -> float:
    """Seconds between a node's turn dying of an outage and the next probe."""
    return float(_fault_kinds.probe_wait_s(probes))


def outage_active(root: Optional[_Root], now: float) -> bool:
    """Whether the tree saw an outage within OUTAGE_WINDOW_S; an episode
    that has aged out is forgotten so the next one is reported afresh."""
    if root is None or root.outage_at is None:
        return False
    if now - root.outage_at > OUTAGE_WINDOW_S:
        root.outage_at, root.outage_kind, root.outage_told = None, "", False
        return False
    return True


def read_in_outage(root: Optional[_Root], now: float, cause: str, reason: str,
                   outcome: Dict[str, Any], node_id: str = "") -> Tuple[str, str]:
    """``classify``'s verdict, read against what the tree has seen.  An
    outage death is noted on the tree.  A death with no error text while the
    tree is in outage is the same outage: a connection the provider closed
    in mid-stream leaves ``interrupted`` and nothing else on the record, and
    before this it was restarted three times inside the fault and given up.

    ``node_id`` is the node whose turn this is.  One that a release
    restarted and that is dead of the credential again while the release
    lasts refutes the release (``_release_refuted``); a turn that ran to its
    end shows the credential works, and clears that."""
    if root is None:
        return cause, reason
    if cause == "infra":
        root.outage_at, root.outage_kind = now, reason
        if "authentication" in reason:
            root.auth_wait = True
            if (node_id in _release_probed.get(root.root_id, ())
                    and _released.get(root.root_id, 0.0) > now):
                _release_refuted.add(root.root_id)
        return cause, reason
    if cause == "complete":
        _release_refuted.discard(root.root_id)
    # Only a turn that ran and was cut off.  One that never started
    # (``unanswered``: a continuation nobody typed into) is not a death of
    # the outage, and is restarted on the ordinary schedule.
    if (cause == "died" and not outcome.get("error")
            and outcome.get("status") in ("interrupted", "streaming", "error")
            and outage_active(root, now)):
        return "infra", f"{root.outage_kind or 'outage'}, seen in this run"
    return cause, reason


def outage_text(kind: str) -> str:
    """The note the root's record gets once per outage episode.

    A person reads it as well as the model, so it says what happened and
    what happens next in plain words, not in this module's vocabulary
    (node, pass, probe)."""
    cred = "authentication" in kind
    lines = [f"{NOTICE_PREFIX}: the model service was unreachable ({kind}) for a turn of "
             "this unattended run. The user did not type this.]",
             "A conversation of this run whose turn fails this way is not given up. It is "
             "tried again after 5 minutes, then after 10, 20 and 40, and then every 60 "
             "minutes, and these attempts do not count toward its restart limit. Only one "
             "conversation is tried at a time, so a single turn tests whether the service "
             "is back. The run continues by itself once it is."]
    if cred:
        lines.append("The credentials have expired, so no attempt can succeed until they "
                     "are renewed (run mwinit). They are checked every minute, and as soon "
                     "as they are valid every waiting conversation is restarted, one time "
                     "each. Until then only one conversation is tried per hour.")
    lines.append('To check now instead of waiting for the next attempt, use the "Check '
                 'and resume" button on this notice or chat_supervise(action="resume").')
    return "\n".join(lines)


def _infra_waiting(root_id: str) -> List[Tuple[str, Any]]:
    """The nodes of a tree waiting for their next outage probe."""
    from app.utils import spawn_join as sj
    out = [(cid, c) for j in sj._joins.values() if j.root_id == root_id
           for cid, c in j.children.items()
           if c.last_cause == "infra" and c.since is not None
           and not c.failed and not c.reported]
    root = _roots.get(root_id)
    if root is not None and root.last_cause == "infra" and root.since is not None:
        out.append((root_id, root))
    if root is not None:
        out += [(cid, c) for cid, c in root.aftercare.items()
                if c.last_cause == "infra" and c.since is not None]
    return out


def _verify_sync() -> Tuple[bool, str]:
    from app.plugins import get_active_auth_provider
    provider = get_active_auth_provider()
    if provider is None:
        return True, "no authentication provider"
    ok, message = provider.check_credentials(
        os.environ.get("ZIYA_AWS_PROFILE") or os.environ.get("AWS_PROFILE"),
        os.environ.get("AWS_REGION"))
    return bool(ok), str(message)


async def _default_verify() -> Tuple[bool, str]:
    """``(valid, message)`` from the active auth provider.  Never raises.
    One check at a time: a check that has not answered (a credential process
    hanging on a dead network) is not joined by another every minute, which
    would fill the thread pool every other caller shares."""
    global _verify_fut
    if _verify_fut is not None and not _verify_fut.done():
        return False, "the previous credential check has not answered yet"
    _verify_fut = fut = asyncio.ensure_future(asyncio.to_thread(_verify_sync))
    fut.add_done_callback(lambda f: f.cancelled() or f.exception())
    try:
        return await asyncio.wait_for(asyncio.shield(fut), AUTH_CHECK_TIMEOUT_S)
    except asyncio.TimeoutError:
        return False, f"the credential check did not answer in {int(AUTH_CHECK_TIMEOUT_S)} s"
    except Exception as exc:  # noqa: BLE001
        return False, f"the credential check failed: {exc}"[:300]


def _release(root_id: str, now: float, how: str, caller: str = "") -> List[str]:
    """Lift a tree's outage waits: its waiting nodes are due in the next
    pass, all of them (the running cap still applies), and a deferred wake
    is due too.  Returns the nodes that were waiting."""
    from app.utils import spawn_join as sj
    nodes = [cid for cid, _n in _infra_waiting(root_id)]
    _released[root_id] = now + RELEASE_S
    _release_probed[root_id] = set()
    _release_refuted.discard(root_id)
    _auth_bad.discard(root_id)
    root = _roots.get(root_id)
    if root is not None:
        root.auth_wait = False
    for join in sj._joins.values():
        if join.root_id == root_id and join.next_wake_at > now:
            join.next_wake_at = now
    _log(root_id, "outage_resumed", how=how, nodes=nodes, caller=caller)
    save(root_id)
    return nodes


_HOW = {
    "error": "ended with an error",
    "interrupted": "was interrupted before it finished",
    "streaming": "was cut off when the server stopped",
    "superseded": "was replaced before it finished",
    "unanswered": "did not start",
}


def _how(outcome: Dict[str, Any]) -> str:
    text = _HOW.get(str(outcome.get("status")), "ended before it finished")
    return f"{text} ({outcome['error']})" if outcome.get("error") else text


def _exhausted(cause: str, outcome: Dict[str, Any], pokes: int) -> str:
    if cause == "unreported":
        return (f"did not report after {pokes} reminder(s)" if pokes
                else "finished without reporting")
    return f"its turn {_how(outcome)}" + (f"; restarted {pokes} time(s)" if pokes else "")


def poke_text(cause: str, outcome: Dict[str, Any], attempt: int, has_parent: bool,
              reported: bool = False, lone: bool = False) -> str:
    """The notice a restarted or reminded node reads.  ``reported``: it has
    already posted its report and was working on after that.  ``lone``: it
    is in no spawn tree (``_Root.lone``)."""
    if reported:
        report = ('if that leaves you with anything to add to the report you already posted, '
                  'post only what is new to the conversation that started you with '
                  'chat_post(chat_id="parent", mode="context"), as an addendum. It has your '
                  'report and is not waiting for you. If there is nothing to add, say so and '
                  'end the turn')
    else:
        report = _report_phrase(has_parent, lone)
    return _poke_text(cause, outcome, attempt, report)


def _report_phrase(has_parent: bool, lone: bool = False) -> str:
    if lone:
        return "finish the answer you were giving"
    return ('post your report to the conversation that started you with '
            'chat_post(chat_id="parent", mode="context"): what you established, the '
            'evidence for each point, anything blocked and why'
            if has_parent else
            "give your answer; the children's reports are the posts above")


def _poke_text(cause: str, outcome: Dict[str, Any], attempt: int, report: str) -> str:
    if cause == "incomplete":
        return (f"{NOTICE_PREFIX}: completion check. The user did not type this.]\n"
                "Every child conversation has finished, and your answer was compared with "
                "the request that started this run. It appears not to deliver or account "
                f"for:\n{outcome.get('missing') or ''}\n"
                "Deliver each item now from the reports above, doing further work if it is "
                "needed, or state for each one exactly why it cannot be delivered.")
    if cause == "work_ended":
        lines = "\n".join(
            f"- {w.get('kind')} {w.get('id')} ({w.get('label')}): {w.get('result')}"
            for w in (outcome.get("work") or [])) or "- (its record is no longer available)"
        return (f"{NOTICE_PREFIX}: background work you started has ended. The user did not "
                "type this.]\n"
                "Your last turn ended while this was still running, so this conversation was "
                f"left alone until it finished:\n{lines}\n"
                "Read the result (job_read for a job, task_run_read for a Task Card run), "
                f"carry on with your assignment, then {report}. If you start more long work, "
                "wait on it inside the turn where you can (job_wait); if you end the turn "
                "with it still running you are resumed again when it ends.")
    if cause == "shutdown":
        return (f"{NOTICE_PREFIX}: the server was stopped while your last turn was running, "
                "and has been started again. The user did not type this.]\n"
                "The stop cut that turn off. Nothing was wrong with the work, and no restart "
                "was counted against this conversation. Carry on from where it stopped: "
                "re-read your last messages and any status file you kept under .ziya/, and "
                "do not redo what is finished. A tool call that was still running when the "
                "server stopped is not shown above and may or may not have taken effect: "
                f"check before repeating anything that changes something. Then {report}.")
    if cause == "paused":
        return (f"{NOTICE_PREFIX}: this conversation was paused while your last turn was "
                "running, and the pause has been lifted. The user did not type this.]\n"
                "The pause cut that turn off. Nothing was wrong with the work, and no restart "
                "was counted against this conversation. Carry on from where it stopped: "
                "re-read your last messages and any status file you kept under .ziya/, and "
                "do not redo what is finished. A tool call that was still running when the "
                "turn was cut off is not shown above and may or may not have taken effect: "
                f"check before repeating anything that changes something. Then {report}.")
    if cause == "infra":
        return (f"{NOTICE_PREFIX}: your last turn {_how(outcome)}. The model service was "
                f"unreachable: an outage, not a fault of the work, so no restart was counted "
                f"against this conversation (probe {attempt}). The user did not type this.]\n"
                "If this turn is running, the service is back. Carry on from where that turn "
                "stopped: re-read your last messages and any status file you kept under "
                f".ziya/, do not redo what is finished, then {report}.")
    if cause == "unreported":
        return (f"{NOTICE_PREFIX}: your turn ended and the conversation that started you has "
                f"no report from you. Reminder {attempt} of {MAX_POKES}. The user did not "
                "type this.]\n"
                "It is waiting for your result and is not resumed until you report or these "
                f"reminders run out. If your assignment is finished, {report}. If it is not "
                "finished, carry on and post when it is. If it cannot be finished, post what "
                "you have, what is blocked and why.")
    return (f"{NOTICE_PREFIX}: your last turn {_how(outcome)}. Restart {attempt} of "
            f"{MAX_POKES}. The user did not type this.]\n"
            "This conversation is part of an unattended run and nobody is watching it. Carry "
            "on from where that turn stopped: re-read your last messages and any status file "
            f"you kept under .ziya/, do not redo what is finished, then {report}. If the same "
            "failure would happen again, take a different route or a smaller step, and say "
            "what failed.")


# ── the default actions ───────────────────────────────────────────────────

async def _default_poke(conversation_id: str, cause: str, text: str,
                        mode: Optional[Dict[str, str]]) -> None:
    from app.utils import spawn_join as sj
    from app.utils.server_turn import start_server_turn
    message_id = await asyncio.to_thread(
        sj._write_notice, conversation_id, text, title=NOTICE_TITLE, flag=NOTICE_FLAG)
    await start_server_turn(
        conversation_id, {"kind": "supervisor", "cause": cause, "messageId": message_id},
        research_mode=mode)


async def _default_cancel(conversation_id: str) -> bool:
    from app.agents import chat_turn_relay
    return await chat_turn_relay.cancel_turn(conversation_id, HUNG_REASON)


def _restart_resume_pending(run_id: str) -> bool:
    try:
        from app.agents import task_run_restart_resume
        return task_run_restart_resume.is_pending(run_id)
    except Exception:  # noqa: BLE001 -- unknown is not pending
        return False


def _work_sync(conversation_id: str) -> List[Dict[str, Any]]:
    """The managed jobs and Task Card runs ``conversation_id`` started:
    ``{kind, id, label, live, result}``.  Sync; run off the loop."""
    from app.utils import chat_spawn
    from app.utils.paths import get_project_dir, get_ziya_home
    out: List[Dict[str, Any]] = []
    loaded = chat_spawn._load(conversation_id)
    if loaded is None:
        return out
    project_id = loaded[0]
    try:
        from app.jobs.manager import get_job_manager
        from app.storage.projects import ProjectStorage
        project = ProjectStorage(get_ziya_home()).get(project_id)
        root = getattr(project, "path", None)
        if root:
            manager = get_job_manager()
            manager.scan(root)             # a job another server started is on disk
            for st in manager.list(project_root=root):
                if st.get("conversation_id") != conversation_id:
                    continue
                live = st.get("state") == "running"
                if live:
                    result = "running"
                elif st.get("state") == "exited":
                    result = f"exited with code {st.get('exit_code')}"
                    if st.get("reason") not in (None, "exit"):
                        result += f" ({st.get('reason')})"
                else:
                    result = f"lost ({st.get('reason') or 'no status was written'})"
                out.append({"kind": "job", "id": str(st.get("job_id")), "live": live,
                            "label": str(st.get("label") or st.get("command") or "")[:80],
                            "result": result})
    except Exception as exc:  # noqa: BLE001 -- unreadable jobs are not work in progress
        logger.debug(f"🧭 SUPERVISOR: could not list jobs for {conversation_id[:8]}: {exc!r}")
    try:
        from app.storage.task_bindings import TaskBindingStorage
        from app.storage.task_runs import TaskRunStorage
        pdir = get_project_dir(project_id)
        runs = TaskRunStorage(pdir)
        for b in TaskBindingStorage(pdir).list_for_chat(conversation_id):
            run = runs.get(b.run_id) if b.run_id else None
            if run is None:
                continue
            # A run the server's restart held and that is about to be
            # resumed (app/agents/task_run_restart_resume.py) is still work
            # in progress: its conversation is not told that it ended.
            resuming = _restart_resume_pending(str(run.id))
            if resuming:
                result = "held by the server restart; being resumed"
            elif run.status in _LIVE_RUN:
                result = str(run.status)
            else:
                result = f"ended {run.status}"
            out.append({"kind": "task run", "id": str(run.id), "label": f"card {run.card_id}",
                        "live": run.status in _LIVE_RUN or resuming, "result": result})
    except Exception as exc:  # noqa: BLE001
        logger.debug(f"🧭 SUPERVISOR: could not list runs for {conversation_id[:8]}: {exc!r}")
    return out


async def _default_work(conversation_id: str) -> List[Dict[str, Any]]:
    return await asyncio.to_thread(_work_sync, conversation_id)


def _default_idle(conversation_id: str) -> Optional[Tuple[float, bool]]:
    from app.agents import chat_turn_relay
    return chat_turn_relay.idle_info(conversation_id)


_JUDGE_SYSTEM = (
    "You check whether an unattended research run delivered what was asked. You are "
    "given the USER REQUEST, the FINAL ANSWER, and a list of BRANCHES THAT FAILED. Do not "
    "judge quality or correctness. Decide only whether each thing the request asked for "
    "is delivered in the answer, or is plainly accounted for there (the answer says it "
    "could not be done and why). Reply with exactly COMPLETE if so. Otherwise reply "
    "MISSING: followed by a short list, one item per line, of what the request asked for "
    "that the answer neither delivers nor accounts for."
)
_REQUEST_MAX, _ANSWER_MAX = 20_000, 30_000


def _request_and_answer(root_id: str) -> Tuple[str, str]:
    from app.utils import chat_spawn
    loaded = chat_spawn._load(root_id)
    if loaded is None:
        return "", ""
    messages = [m for m in (loaded[1].get("messages") or []) if isinstance(m, dict)]

    def last(roles: Tuple[str, ...]) -> str:
        for m in reversed(messages):
            if m.get("role") in roles and isinstance(m.get("content"), str) \
                    and m["content"].strip():
                return m["content"]
        return ""
    return last(_HUMAN)[:_REQUEST_MAX], last(_ASSISTANT)[-_ANSWER_MAX:]


def parse_judge(reply: Optional[str]) -> str:
    """What is missing, or "" when the reply says complete or is unreadable."""
    text = (reply or "").strip()
    if not text.upper().startswith("MISSING"):
        return ""
    return text.split(":", 1)[1].strip()[:4000] if ":" in text else ""


async def _default_judge(root_id: str, failed: List[Dict[str, str]]) -> str:
    """What the root's answer is missing, or "".  A judge that cannot be
    asked finds nothing: the check never holds a finished run open."""
    request, answer = await asyncio.to_thread(_request_and_answer, root_id)
    if not request or not answer:
        return ""
    lines = "\n".join(f"- {f.get('title')}: {f.get('reason')}" for f in failed) or "(none)"
    user = (f"USER REQUEST:\n{request}\n\nFINAL ANSWER:\n{answer}\n\n"
            f"BRANCHES THAT FAILED:\n{lines}")
    try:
        from app.services.model_resolver import call_service_model
        from app.utils.research_gate import JUDGE_CATEGORY
        reply = await call_service_model(
            category=JUDGE_CATEGORY, system_prompt=_JUDGE_SYSTEM,
            user_message=user, max_tokens=1000, temperature=0.0)
    except BaseException as exc:  # noqa: BLE001 -- ServiceInfraError is a BaseException
        if isinstance(exc, (KeyboardInterrupt, SystemExit, GeneratorExit, asyncio.CancelledError)):
            raise
        logger.warning(f"🧭 SUPERVISOR: completion check could not run for {root_id[:8]}: {exc}")
        return ""
    return parse_judge(reply)


# ── one pass ──────────────────────────────────────────────────────────────

def _nodes() -> Set[str]:
    from app.utils import spawn_join as sj
    out = set(_roots)
    for join in sj._joins.values():
        out.add(join.parent_id)
        out.update(join.children)
    for root in _roots.values():
        out.update(root.aftercare)
    return out


def _root_for(conversation_id: str) -> str:
    """``spawn_join.root_of``, also for a child followed after its report
    whose parent's join has closed."""
    from app.utils import spawn_join as sj
    for root_id, root in _roots.items():
        if conversation_id in root.aftercare:
            return root_id
    return sj.root_of(conversation_id)


def _bottom_up() -> List[str]:
    """The waiting parents, deepest first: what a pass does to a child
    (settle it, fail it) is seen by its own parent in the same pass."""
    from app.utils import spawn_join as sj
    above = {cid: j.parent_id for j in sj._joins.values() for cid in j.children}

    def depth(cid: str) -> int:
        n, seen = 0, set()
        while cid in above and cid not in seen:
            seen.add(cid)
            cid = above[cid]
            n += 1
        return n
    return sorted(sj._joins, key=depth, reverse=True)


async def _follow_up(conversation_id: str, node: Any, now: float, *, has_parent: bool,
                     on: bool, outcome: Callable[[str], Awaitable[Dict[str, Any]]],
                     poke: Callable[..., Awaitable[None]],
                     work: Callable[[str], Awaitable[List[Dict[str, Any]]]],
                     slot: Callable[[str], bool] = lambda _cid: True,
                     root: Optional[_Root] = None,
                     probe_gate: Callable[[], bool] = lambda: True,
                     released: bool = False,
                     reported: bool = False) -> Tuple[str, str]:
    """Act on a node whose turn has ended and that is not settled.

    ``root`` is the tree, for the outage reading (``read_in_outage``);
    ``probe_gate`` says whether a probe may go out now (one per tree per
    pass while the tree is in outage).  ``released``: the tree's outage
    waits are lifted (``_release``) and this node has not had its restart
    under that release, so a probe is due at once.
    ``reported``: the node has already reported; a turn that completed is
    then "done" (nothing to remind it of), and a restart asks only for an
    addendum.

    Returns ``(action, detail)``: "" (nothing to do), "wait" (not due yet),
    "poked" (a turn was started; detail is the cause), "poke_failed"
    (detail is the error), "terminal" (settle it as failed; detail is the
    reason), "complete" (a root whose turn completed), "busy" (it left a job
    or Task Card run going; detail names it) or "resumed" (that work ended
    and a turn was started).
    """
    from app.utils import spawn_join as sj

    async def assess() -> Tuple[str, str, Dict[str, Any]]:
        oc = await outcome(conversation_id)
        if oc.get("elsewhere"):
            return "", "", oc
        cause, reason = classify(oc)
        if node.halted:
            # Its turn was running when the server was stopped.  If that turn
            # is still the record's last word, the stop is why it ended.
            if (on and cause == "died" and not oc.get("error")
                    and oc.get("status") in _HALTED_STATUSES
                    and oc.get("turnId", "") in ("", node.halted)):
                return "due", "shutdown", oc
            node.halted = ""               # a later turn has ended since
        if getattr(node, "pause_cut", False):
            # A pause cancelled its turn and has been lifted.  If that turn
            # is still the record's last word, carry it on.
            if (on and cause == "died" and not oc.get("error")
                    and oc.get("status") in _HALTED_STATUSES):
                return "due", "paused", oc
            node.pause_cut = False         # a later turn has ended since
        if on:
            cause, reason = read_in_outage(root, now, cause, reason, oc, conversation_id)
        if cause in _TERMINAL:
            return "terminal", reason, oc
        if cause == "infra" and on:
            # The service, not the node, failed: probe it (probe_wait_s)
            # without spending a restart.  Switched off, it settles as any
            # other error does.
            return "due", "infra", oc
        if cause == "complete" and on:
            # Its turn ended on purpose with work still going: not a node
            # that forgot to report.
            items = await work(conversation_id)
            live = [w for w in items if w.get("live")]
            if live:
                return "busy", "", {**oc, "work": live}
            if node.busy and node.resumes < MAX_WORK_RESUMES:
                return "work_ended", "", {
                    **oc, "work": [w for w in items if str(w.get("id")) in node.busy]}
        if cause == "complete":
            if reported:
                return "done", "", oc
            if not has_parent:
                return "complete", "", oc
            cause = "unreported"
        if not on or node.pokes >= MAX_POKES:
            return "terminal", _exhausted(cause, oc, node.pokes if on else 0), oc
        return "due", cause, oc

    async def on_work(verdict: str, oc: Dict[str, Any]) -> Optional[Tuple[str, str]]:
        if verdict == "busy":
            ids = [str(w.get("id")) for w in oc["work"]]
            changed = ids != node.busy
            node.busy, node.since = ids, None
            names = ", ".join(f"{w.get('kind')} {w.get('id')}" for w in oc["work"])
            return ("busy", names) if changed else ("wait", "")
        if verdict != "work_ended":
            return None
        if not slot(conversation_id):      # running cap reached: next pass
            return "wait", ""
        waited = list(node.busy)
        node.resumes += 1
        node.busy, node.since = [], None
        text = poke_text("work_ended", oc, node.resumes, has_parent, reported,
                         lone=bool(getattr(node, "lone", False)))
        try:
            await poke(conversation_id, "work_ended", text, sj.turn_mode(conversation_id))
        except Exception as exc:  # noqa: BLE001 -- tried again on the next pass
            node.busy = waited
            return "poke_failed", str(exc)[:300]
        return "resumed", "work_ended"

    oc: Optional[Dict[str, Any]] = None
    if node.since is None:
        verdict, detail, oc = await assess()
        handled = await on_work(verdict, oc)
        if handled is not None:
            return handled
        if verdict != "due":
            return verdict, detail
        node.since, node.last_cause = now, detail
    if node.last_cause == "infra":
        delay = 0.0 if released else probe_wait_s(node.probes)
    elif node.last_cause in ("shutdown", "paused"):
        delay = 0.0                        # the server is back, or the pause is lifted
    else:
        delays = NUDGE_DELAYS if node.last_cause == "unreported" else DIED_DELAYS
        delay = delays[min(node.pokes, len(delays) - 1)]
    if now - node.since < delay:
        return "wait", ""
    if oc is None:                         # seen on an earlier pass: look again
        verdict, detail, oc = await assess()
        handled = await on_work(verdict, oc)
        if handled is not None:
            return handled
        if verdict != "due":
            node.since = None
            return verdict, detail
        node.last_cause = detail
    if not slot(conversation_id):
        # The lineage's running cap is reached (chat_spawn.has_slot).  No
        # attempt is spent; a turn ending requests the next pass.
        return "wait", ""
    if node.last_cause == "infra" and not probe_gate():
        # Another node of this tree is probing the service this pass.
        return "wait", ""
    if node.last_cause == "infra":
        node.probes += 1
        attempt = node.probes
    elif node.last_cause == "shutdown":
        # Spent whether or not the turn starts: a resume that cannot be made
        # is an ordinary restart from then on, with its delays and budget.
        node.halted, attempt = "", 0
    elif node.last_cause == "paused":
        node.pause_cut, attempt = False, 0
    else:
        node.pokes += 1
        node.probes = 0
        attempt = node.pokes
    node.since = None
    text = poke_text(node.last_cause, oc, attempt, has_parent, reported,
                     lone=bool(getattr(node, "lone", False)))
    try:
        await poke(conversation_id, node.last_cause, text, sj.turn_mode(conversation_id))
    except Exception as exc:  # noqa: BLE001 -- the attempt is spent; the next waits its delay
        node.since = now
        return "poke_failed", str(exc)[:300]
    return "poked", node.last_cause


def _fail_child(join: Any, child_id: str, child: Any, reason: str) -> None:
    child.failed, child.reason, child.since = True, reason, None
    root = _roots.get(join.root_id)
    if root is not None:
        # The parent is kept so ``retry`` can wait the parent on the node
        # again after its join has closed.
        root.failed.append({"id": child_id, "title": child.title, "reason": reason,
                            "parent": join.parent_id})
    _log(join.root_id, "failed", node=child_id, parent=join.parent_id, reason=reason)


async def _tell_outage(root: _Root, now: float) -> bool:
    """Write the outage note on the root's record, once per episode."""
    if root.outage_told or not outage_active(root, now):
        return False
    from app.utils import spawn_join as sj
    root.outage_told = True
    _log(root.root_id, "outage", kind=root.outage_kind)
    try:
        await asyncio.to_thread(sj._write_notice, root.root_id, outage_text(root.outage_kind),
                                title=NOTICE_TITLE, flag=NOTICE_FLAG,
                                action={"kind": "resume_outage", "rootId": root.root_id})
    except Exception as exc:  # noqa: BLE001 -- the probing goes on regardless
        logger.debug(f"🧭 SUPERVISOR: could not note the outage on {root.root_id[:8]}: {exc!r}")
    return True


async def _close(root_id: str, how: str) -> None:
    """End supervision of a tree.  A run in which something was retried or
    failed leaves a note on the root saying so."""
    from app.utils import spawn_join as sj
    from app.utils.ziya_links import chat_link
    root = _roots.pop(root_id, None)
    for parent_id in [p for p, j in sj._joins.items() if j.root_id == root_id]:
        sj._joins.pop(parent_id, None)
    try:
        _state_path(root_id).unlink(missing_ok=True)
    except OSError:
        pass
    retried = root.retried if root else 0
    failed = root.failed if root else []
    _log(root_id, "closed", how=how, retried=retried, failed=len(failed))
    if not (retried or failed):
        return
    lines = [f"{NOTICE_PREFIX}: this unattended run has ended ({how}). The user did not "
             "type this.]",
             f"{retried} turn(s) were restarted or reminded along the way."]
    if failed:
        lines.append("Branches that did not deliver:")
        lines += [f"- \u201c{f.get('title')}\u201d ({chat_link(f.get('id'))}): {f.get('reason')}"
                  for f in failed]
    try:
        await asyncio.to_thread(sj._write_notice, root_id, "\n".join(lines),
                                title=NOTICE_TITLE, flag=NOTICE_FLAG)
    except Exception as exc:  # noqa: BLE001
        logger.debug(f"🧭 SUPERVISOR: could not write the summary for {root_id[:8]}: {exc!r}")


async def no_judge(_root_id: str, _failed: List[Dict[str, str]]) -> str:
    """A completion check that finds nothing missing (no model call)."""
    return ""


async def run_pass(
    *, now: Optional[float] = None,
    active_ids: Optional[Callable[[], Any]] = None,
    wake: Optional[Callable[[Any, str, bool], Awaitable[None]]] = None,
    poke: Optional[Callable[..., Awaitable[None]]] = None,
    judge: Optional[Callable[[str, List[Dict[str, str]]], Awaitable[str]]] = None,
    cancel: Optional[Callable[[str], Awaitable[bool]]] = None,
    idle: Optional[Callable[[str], Optional[Tuple[float, bool]]]] = None,
    outcome: Optional[Callable[[str], Awaitable[Dict[str, Any]]]] = None,
    work: Optional[Callable[[str], Awaitable[List[Dict[str, Any]]]]] = None,
    verify: Optional[Callable[[], Awaitable[Tuple[bool, str]]]] = None,
) -> Dict[str, List[str]]:
    """One pass over every supervised tree.  Returns what was done:
    ``woken``, ``poked``, ``resumed``, ``failed``, ``cancelled`` and
    ``closed`` ids.  ``verify`` is the credential check for trees waiting
    out an expired credential; without one the pass makes no check (the
    passes the server runs give ``_default_verify``)."""
    global _pass_lock
    if _pass_lock is None:
        _pass_lock = asyncio.Lock()
    async with _pass_lock:
        from app.utils import spawn_join as sj
        return await _pass(
            time.time() if now is None else now,
            active_ids or sj._default_active, wake or sj._default_wake,
            poke or _default_poke, judge or _default_judge,
            cancel or _default_cancel, idle or _default_idle,
            outcome or _default_outcome, work or _default_work, verify)


async def _pass(now: float, active_ids: Callable[[], Any], wake: Any, poke: Any,
                judge: Any, cancel: Any, idle: Any, outcome: Any,
                work: Any, verify: Any = None) -> Dict[str, List[str]]:
    from app.utils import spawn_join as sj
    out: Dict[str, List[str]] = {k: [] for k in
                                 ("woken", "poked", "resumed", "failed", "cancelled",
                                  "closed")}
    on = enabled()
    from app.utils import chat_spawn

    def slot(cid: str) -> bool:
        # Restarts, reminders and wakes run under the same cap as first
        # turns.  They come before the queue drain at the end of the pass,
        # so work already begun is finished before more is started.
        return chat_spawn.has_slot(cid, list(active_ids()))

    # One outage probe per tree per pass: the service is tested by one
    # turn, and the dead nodes are restarted one per pass once it answers,
    # not all within the same second.
    probed: Set[str] = set()

    def lifted(root_id: str) -> bool:
        return _released.get(root_id, 0.0) > now

    def free(root_id: str, cid: str) -> bool:
        """Whether ``cid`` is restarted without a wait: its tree's waits
        are lifted and it has not had its restart under that release."""
        return lifted(root_id) and cid not in _release_probed.get(root_id, ())

    def probe_gate(root_id: str, node: Any, cid: str) -> Callable[[], bool]:
        def ok() -> bool:
            if free(root_id, cid):
                # The service was checked: all go, each of them once.
                _release_probed.setdefault(root_id, set()).add(cid)
                return True
            if root_id in probed:
                return False
            if (root_id in _auth_bad and now - _tree_probed_at.get(root_id, float("-inf"))
                    < INFRA_PROBE_MAX_S):
                # The credential check says no probe can succeed.
                return False
            # The node that has been probed least goes first, so the probes
            # rotate over the dead nodes instead of the first in order
            # taking every pass.
            waiting = [c for j in sj._joins.values() if j.root_id == root_id
                       for c in j.children.values()
                       if c.last_cause == "infra" and not c.failed and not c.reported]
            tree_root = _roots.get(root_id)
            if tree_root is not None and tree_root.last_cause == "infra":
                waiting.append(tree_root)
            if waiting and node.probes > min(c.probes for c in waiting):
                return False
            probed.add(root_id)
            _tree_probed_at[root_id] = now
            return True
        return ok

    # A turn that has gone quiet outside a tool call.  Its end is seen as
    # "interrupted" on the next pass, which its own ending requests.
    if on:
        for cid in _nodes():
            info = idle(cid)
            if info and not info[1] and info[0] >= HUNG_S:
                if await cancel(cid):
                    out["cancelled"].append(cid)
                    _log(_root_for(cid), "cancelled_hung", node=cid, idle_s=int(info[0]))

    # Trees waiting out an expired credential: once it is valid, every
    # waiting node is due in this pass.
    if on and verify is not None:
        verdict: Optional[bool] = None
        for root_id, root in list(_roots.items()):
            if not root.auth_wait or lifted(root_id) or root_id in _release_refuted \
                    or not _infra_waiting(root_id) \
                    or now - _auth_checked.get(root_id, float("-inf")) < AUTH_CHECK_S:
                continue
            _auth_checked[root_id] = now
            if verdict is None:            # one check serves every tree
                verdict = (await verify())[0]
            if verdict:
                out.setdefault("released", []).extend(
                    _release(root_id, now, "credentials valid"))
            else:
                _auth_bad.add(root_id)
    for stale in [r for r, until in _released.items() if until <= now or r not in _roots]:
        _released.pop(stale, None)
        _release_probed.pop(stale, None)
    for gone in [r for r in _tree_probed_at if r not in _roots]:
        _tree_probed_at.pop(gone, None)
    _release_refuted.intersection_update(_roots)
    _auth_bad.intersection_update(_roots)

    async def after_report(root_id: str, root: Optional[_Root], cid: str, node: Any,
                           active: Set[str]) -> bool:
        """Follow a child that has reported and whose turn has ended.  Cut
        off, it is restarted to finish; its parent is not made to wait.
        Returns whether anything changed."""
        if node.after == "":
            # What it spent getting to its report is not held against it.
            node.pokes, node.probes, node.since, node.last_cause = 0, 0, None, ""
            node.busy, node.after = [], "open"
        before = (node.since, node.pokes, node.probes, node.halted)
        action, detail = await _follow_up(
            cid, node, now, has_parent=True, on=True, outcome=outcome, poke=poke, work=work,
            slot=slot, root=root, probe_gate=probe_gate(root_id, node, cid),
            released=free(root_id, cid), reported=True)
        if action in ("done", "terminal"):
            node.after, node.since = "done", None
            if action == "terminal":
                _log(root_id, "after_report_ended", node=cid, reason=detail)
        elif action == "poked":
            node.started = True
            active.add(cid)
            out["poked"].append(cid)
            if root is not None and detail not in _UNCOUNTED:
                root.retried += 1
            _log(root_id, "poked", node=cid, cause=detail, after_report=True,
                 attempt=node.probes if detail == "infra" else node.pokes)
        elif action == "poke_failed":
            _log(root_id, "poke_failed", node=cid, attempt=node.pokes, error=detail)
        elif action == "busy":
            _log(root_id, "waiting_on_work", node=cid, work=detail)
        elif action == "resumed":
            node.started = True
            active.add(cid)
            out["resumed"].append(cid)
            _log(root_id, "resumed_after_work", node=cid, resume=node.resumes)
        return action not in ("", "wait") or before != (
            node.since, node.pokes, node.probes, node.halted)

    # A handoff moves the responsibility: the continuation is what is waited
    # on, followed and reported to from here on.
    out["followed"] = await _follow_handoffs(set(active_ids()))
    # Before any parent is resumed: a wake's notice says the reports are in
    # the conversation, which is false for one that continues another.
    out["recovered"] = await _recover_reports()

    for parent_id in _bottom_up():
        join = sj._joins.get(parent_id)
        if join is None:
            continue
        active = set(active_ids())       # fresh: an earlier action starts a turn
        root = _roots.get(join.root_id)
        dirty = False
        for cid, child in list(join.children.items()):
            if child.paused:
                # Held (pause_children): nothing is restarted, reminded or
                # followed until the pause is lifted.
                continue
            state = sj.child_state(cid, child, active)
            if (state not in ("running", "waiting", "queued") and root is not None
                    and (root.addenda.get(cid) or {}).get("posts")):
                # Its own children's addendum batch will resume it, not a
                # reminder competing with that follow-up turn.
                continue
            if state == "reported" and on and child.after != "done":
                # Its report is in; how its turn then ended is still its
                # business, and the parent's wake does not depend on it.
                if await after_report(join.root_id, root, cid, child, active):
                    dirty = True
                continue
            if state != "silent":
                if state == "reported":
                    continue
                if child.since is not None or child.busy:
                    child.since, child.busy, dirty = None, [], True
                continue
            before = (child.since, child.pokes, child.probes, child.halted)
            action, detail = await _follow_up(
                cid, child, now, has_parent=True, on=on, outcome=outcome, poke=poke,
                work=work, slot=slot, root=root,
                probe_gate=probe_gate(join.root_id, child, cid),
                released=free(join.root_id, cid))
            if action == "terminal":
                _fail_child(join, cid, child, detail)
                out["failed"].append(cid)
            elif action == "poked":
                child.started = True
                active.add(cid)
                out["poked"].append(cid)
                # An outage probe, or a resume after a server stop, is not a
                # retry of the node's work.
                if root is not None and detail not in _UNCOUNTED:
                    root.retried += 1
                _log(join.root_id, "poked", node=cid, cause=detail,
                     attempt=child.probes if detail == "infra" else child.pokes)
            elif action == "poke_failed":
                child.error = detail
                _log(join.root_id, "poke_failed", node=cid, attempt=child.pokes, error=detail)
            elif action == "busy":
                _log(join.root_id, "waiting_on_work", node=cid, work=detail)
            elif action == "resumed":
                child.started = True
                active.add(cid)
                out["resumed"].append(cid)
                _log(join.root_id, "resumed_after_work", node=cid, resume=child.resumes)
            dirty = dirty or action in ("terminal", "poked", "poke_failed", "busy", "resumed") \
                or before != (child.since, child.pokes, child.probes, child.halted)
        if root is not None and await _tell_outage(root, now):
            dirty = True

        st = sj.states(join, active)
        if (all(sj.owes_nothing(s, join.children[c]) for c, s in st.items())
                and parent_id not in active and not _is_paused(parent_id)
                and now >= join.next_wake_at and slot(parent_id)
                and not (await outcome(parent_id)).get("elsewhere")):
            # Removed first: the resumed turn may spawn and register again.
            sj._joins.pop(parent_id, None)
            # Register before awaiting the wake: a child can post during it.
            new_batch = root is not None and on and parent_id not in root.addenda
            if new_batch:
                root.addenda[parent_id] = {
                    "children": list(join.children), "posts": 0, "mode": join.mode,
                    "wakes": 0, "nextWakeAt": 0.0}
            if root is not None and parent_id in root.addenda and not new_batch:
                batch = root.addenda[parent_id]
                batch["children"] = list(dict.fromkeys(batch["children"] + list(join.children)))
            try:
                await wake(join, sj.notice_text(join, st, True), True)
            except Exception as exc:  # noqa: BLE001 -- one parent must not stop the others
                if new_batch:
                    root.addenda.pop(parent_id, None)
                from app.utils.infra_errors import is_infra_error
                if is_infra_error(exc):
                    # The service, not the parent: wait and try again, with
                    # no wake counted.
                    join.next_wake_at = now + INFRA_PROBE_S
                    sj._joins.setdefault(parent_id, join)
                    _log(join.root_id, "wake_deferred", node=parent_id, error=str(exc)[:300])
                    save(join.root_id)
                    continue
                join.wakes += 1
                _log(join.root_id, "wake_failed", node=parent_id, attempt=join.wakes,
                     error=str(exc)[:300])
                if join.wakes < MAX_WAKES:
                    join.next_wake_at = now + WAKE_DELAYS[
                        min(join.wakes - 1, len(WAKE_DELAYS) - 1)]
                    sj._joins.setdefault(parent_id, join)
                else:
                    reason = f"could not be resumed after its children finished ({exc})"[:300]
                    above = next((j for j in sj._joins.values() if parent_id in j.children), None)
                    if above is not None:
                        _fail_child(above, parent_id, above.children[parent_id], reason)
                        out["failed"].append(parent_id)
                    elif root is not None:
                        root.failed.append({"id": parent_id, "title": "this conversation",
                                            "reason": reason})
                        await _close(join.root_id, "its root could not be resumed")
                        out["closed"].append(join.root_id)
            else:
                out["woken"].append(parent_id)
                if root is not None and on:
                    # Still working, or being restarted, after reporting:
                    # followed from the tree now that the join is closed.
                    for cid, child in join.children.items():
                        if child.reported and child.after != "done":
                            root.aftercare[cid] = child
                if root is not None and join.root_id == parent_id:
                    root.resumed, root.since = True, None
                _log(join.root_id, "woken", node=parent_id,
                     reported=sum(1 for c in join.children.values() if c.reported),
                     children=len(join.children))
            dirty = True
        if dirty:
            save(join.root_id)

    # Children followed after their report, their parent already resumed.
    for root_id, root in list(_roots.items()):
        if not root.aftercare:
            continue
        if not on:
            root.aftercare.clear()
            save(root_id)
            continue
        active = set(active_ids())
        changed = False
        for cid, node in list(root.aftercare.items()):
            if (cid in active or sj.pending(cid) or node.paused
                    or (root.addenda.get(cid) or {}).get("posts")):
                if node.since is not None:
                    node.since, changed = None, True
                continue
            if await after_report(root_id, root, cid, node, active):
                changed = True
            if node.after == "done":
                root.aftercare.pop(cid, None)
                changed = True
        if changed:
            save(root_id)

    # Batch addendums per parent, never interrupting a running parent or
    # waking once per post. Keep a failed wake pending on the normal schedule.
    for root_id, root in list(_roots.items()):
        for parent_id, batch in list(root.addenda.items()):
            active = set(active_ids())
            if any(cid in active or cid in root.aftercare or sj.pending(cid)
                   for cid in batch["children"]):
                continue
            elsewhere = False
            for cid in batch["children"]:
                if (await outcome(cid)).get("elsewhere"):
                    elsewhere = True
                    break
            if elsewhere:
                continue
            if not batch["posts"] or not on:
                root.addenda.pop(parent_id, None)
                save(root_id)
                continue
            if (parent_id in active or sj.pending(parent_id) or not slot(parent_id)
                    or now < batch["nextWakeAt"] or _is_paused(parent_id)):
                continue
            oc = await outcome(parent_id)
            if oc.get("elsewhere"):
                continue
            if classify(oc)[0] in _TERMINAL:
                root.addenda.pop(parent_id, None)
                _log(root_id, "addenda_not_resumed", node=parent_id, reason=oc.get("status"))
                save(root_id)
                continue
            text = (f"{NOTICE_PREFIX}: the children have finished their follow-up work. "
                    "The user did not type this.]\n"
                    "At least one child posted an addendum after your initial reports arrived. "
                    "Read the later child posts above and incorporate useful corrections or "
                    "additional findings into your answer. Do not redo completed work.")
            join = sj._Join(parent_id, root_id=root_id, mode=batch.get("mode"))
            try:
                await wake(join, text, True)
            except Exception as exc:  # noqa: BLE001 -- leave other parents runnable
                from app.utils.infra_errors import is_infra_error
                if is_infra_error(exc):
                    batch["nextWakeAt"] = now + INFRA_PROBE_S
                else:
                    batch["wakes"] += 1
                    batch["nextWakeAt"] = now + WAKE_DELAYS[
                        min(batch["wakes"] - 1, len(WAKE_DELAYS) - 1)]
                    if batch["wakes"] >= MAX_WAKES:
                        root.addenda.pop(parent_id, None)
                _log(root_id, "addenda_wake_failed", node=parent_id, error=str(exc)[:300])
            else:
                root.addenda.pop(parent_id, None)
                root.since = None
                out["woken"].append(parent_id)
                _log(root_id, "addenda_woken", node=parent_id, posts=batch["posts"])
            save(root_id)

    # Roots: a tree with no open join has only its root left to finish.
    for root_id in list(_roots):
        root = _roots.get(root_id)
        if root is None:
            continue
        if any(j.root_id == root_id for j in sj._joins.values()) \
                or root_id in set(active_ids()) or root_id in out["woken"]:
            root.since = None
            continue
        if root.paused:
            # Held (pause_children): not followed, restarted or closed
            # until the pause is lifted.
            root.since = None
            continue
        if not root.resumed:
            await _close(root_id, "no child is waited on any more")
            out["closed"].append(root_id)
            continue
        action, detail = await _follow_up(
            root_id, root, now, has_parent=False, on=on, outcome=outcome, poke=poke,
            work=work, slot=slot, root=root, probe_gate=probe_gate(root_id, root, root_id),
            released=free(root_id, root_id))
        await _tell_outage(root, now)
        if action == "poked":
            if detail not in _UNCOUNTED:
                root.retried += 1
            out["poked"].append(root_id)
            _log(root_id, "poked", node=root_id, cause=detail,
                 attempt=root.probes if detail == "infra" else root.pokes)
        elif action == "poke_failed":
            _log(root_id, "poke_failed", node=root_id, attempt=root.pokes, error=detail)
        elif action == "busy":
            _log(root_id, "waiting_on_work", node=root_id, work=detail)
        elif action == "resumed":
            out["resumed"].append(root_id)
            _log(root_id, "resumed_after_work", node=root_id, resume=root.resumes)
        elif action == "terminal":
            if not root.lone:              # one conversation: no run to sum up
                root.failed.append(
                    {"id": root_id, "title": "this conversation", "reason": detail})
            await _close(root_id, detail)
            out["closed"].append(root_id)
            continue
        elif action == "complete":
            missing = ""
            if on and not root.checked:
                root.checked = True
                save(root_id)
                missing = await judge(root_id, list(root.failed))
            if missing:
                text = poke_text("incomplete", {"missing": missing}, 1, False)
                try:
                    await poke(root_id, "incomplete", text, sj.turn_mode(root_id))
                    root.retried += 1
                    out["poked"].append(root_id)
                    _log(root_id, "poked", node=root_id, cause="incomplete")
                except Exception as exc:  # noqa: BLE001
                    _log(root_id, "poke_failed", node=root_id, error=str(exc)[:300])
                    await _close(root_id, "complete; the completion check could not resume it")
                    out["closed"].append(root_id)
                    continue
            elif root.aftercare or root.addenda:
                # Complete, but children are still adding to their reports:
                # the tree stays open so they are followed.
                pass
            else:
                await _close(root_id, "complete")
                out["closed"].append(root_id)
                continue
        save(root_id)
    # Children waiting for a slot under the running cap, last: what this
    # pass restarted or woke has taken its slot already.
    await chat_spawn.drain_queue(active_ids)
    return out


# ── a server stop ─────────────────────────────────────────────────────────

def _node_for(conversation_id: str) -> Tuple[Any, str]:
    """``(node, root id)`` for a conversation held by a supervised tree: its
    entry in the join that waits on it, in a tree's after-report list, or
    the root itself.  ``(None, "")`` when no tree holds it."""
    from app.utils import spawn_join as sj
    for join in sj._joins.values():
        child = join.children.get(conversation_id)
        if child is not None:
            return child, join.root_id
    for root_id, root in _roots.items():
        if conversation_id in root.aftercare:
            return root.aftercare[conversation_id], root_id
    root = _roots.get(conversation_id)
    return (root, conversation_id) if root is not None else (None, "")


def note_shutdown(turns: List[Tuple[str, str]]) -> List[str]:
    """The server is stopping with these server-started turns still running:
    ``(conversation id, turn id)`` from ``chat_turn_relay.halt_for_shutdown``.

    Each is marked on the node of the tree that holds it.  A conversation in
    no tree becomes a tree of one (``_Root.lone``).  The state is written
    now, before the process ends, so the next server start claims these
    trees like any other and its first pass resumes each turn at once, with
    no restart counted (``_follow_up``, cause "shutdown").  Until now such a
    node was restarted after a minute at the cost of one of its three
    restarts, and a turn in no tree was not resumed at all.

    Sync, on the loop's thread.  Never raises.  Returns the conversations
    recorded."""
    noted: List[str] = []
    if not enabled():
        return noted
    touched: Dict[str, List[str]] = {}
    for conversation_id, turn_id in turns:
        try:
            if not conversation_id:
                continue
            node, root_id = _node_for(conversation_id)
            if node is None:
                node = _roots[conversation_id] = _Root(
                    conversation_id, resumed=True, checked=True, lone=True)
                root_id = conversation_id
            node.halted = str(turn_id or "unknown")
            node.since = None
            touched.setdefault(root_id, []).append(conversation_id)
            noted.append(conversation_id)
        except Exception as exc:  # noqa: BLE001 -- one node must not stop the rest
            logger.warning(f"🧭 SUPERVISOR: could not record the stop for "
                           f"{str(conversation_id)[:8]}: {exc!r}")
    for root_id, nodes in touched.items():
        save(root_id)
        _log(root_id, "halted", nodes=nodes)
    return noted


# ── what fires a pass ─────────────────────────────────────────────────────

def note_turn_end(conversation_id: Optional[str]) -> None:
    """Called by the relay when any turn ends.  Never raises."""
    try:
        from app.utils import chat_spawn, spawn_digest
        spawn_digest.note_activity(conversation_id)
        if _auto and _roots and conversation_id and conversation_id in _nodes():
            request_pass()                 # the pass drains the start queue
        elif chat_spawn.queued_count():
            chat_spawn.request_drain()     # a slot may have been freed
    except Exception as exc:  # noqa: BLE001
        logger.debug(f"🧭 SUPERVISOR: turn-end hook failed: {exc!r}")


def request_pass() -> None:
    """Run a pass soon.  A request made while one is running makes it run
    once more when it has finished."""
    global _pass_task, _pass_again
    if _pass_task is not None and not _pass_task.done():
        _pass_again = True
        return
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        return
    # An empty context: the caller's is some conversation's turn.
    _pass_task = loop.create_task(_requested(), context=contextvars.Context())


async def _requested() -> None:
    global _pass_again
    while True:
        _pass_again = False
        try:
            await run_pass(verify=_default_verify)
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001
            logger.warning(f"🧭 SUPERVISOR: pass failed: {exc!r}")
        if not _pass_again:
            return


async def _sweep() -> None:
    while True:
        await asyncio.sleep(SWEEP_S)
        try:
            await claim_orphans()
            if _roots:
                await run_pass(verify=_default_verify)
            else:
                from app.utils import chat_spawn
                await chat_spawn.drain_queue()
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001
            logger.warning(f"🧭 SUPERVISOR: sweep failed: {exc!r}")


def ensure_loop() -> None:
    """Start the sweep in this process and let turn ends request passes."""
    global _auto, _loop_task, _loop
    _auto = True
    if _loop_task is not None and not _loop_task.done():
        return
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        return
    _loop = loop
    _loop_task = loop.create_task(_sweep(), context=contextvars.Context())


def on_handoff_committed(source_id: Optional[str]) -> bool:
    """A person committed a handoff of ``source_id`` (app/api/handoff.py).
    If it holds a place in a supervised tree, run a pass soon so its
    continuation takes that place now (``_follow_handoffs``) rather than at
    the next sweep or turn end.  Callable from any thread; never raises.
    Returns whether a pass was requested."""
    try:
        if not source_id or source_id not in _nodes():
            return False
        loop = _loop
        if loop is None or loop.is_closed():
            return False
        loop.call_soon_threadsafe(request_pass)
        return True
    except Exception as exc:  # noqa: BLE001
        logger.debug(f"🧭 SUPERVISOR: handoff hook failed: {exc!r}")
        return False


async def start() -> List[str]:
    """Server start: take over the trees a previous process left, and begin
    the sweep.  Returns the roots taken over.  Never raises."""
    try:
        claimed = await claim_orphans()
        ensure_loop()
        if _roots:
            request_pass()
        return claimed
    except Exception as exc:  # noqa: BLE001
        logger.warning(f"🧭 SUPERVISOR: start failed: {exc!r}")
        return []


# ── one conversation taking another's place ───────────────────────────────

class ReplaceError(RuntimeError):
    """The replacement was refused; nothing was changed."""


def _replace_records(old_id: str, new_id: str) -> str:
    """Give ``new_id`` the parentage ``old_id`` has, so
    ``chat_post(chat_id="parent")`` from it reaches whoever waits on
    ``old_id``.  Returns the replacement's title.  Sync; run off the loop."""
    from app.utils import chat_post, chat_spawn
    from app.utils.chat_message_ops import chat_record_lock
    from app.utils.research_mode import CHILD_FIELD
    old, new = chat_spawn._load(old_id), chat_spawn._load(new_id)
    if old is None:
        raise ReplaceError(f"No conversation found with id {old_id!r}.")
    if new is None:
        raise ReplaceError(f"No conversation found with id {new_id!r}.")
    if old[0] != new[0]:
        raise ReplaceError("The replacement must be in the same project.")
    storage = chat_post._storage(new[0])
    with chat_record_lock(storage):
        path = storage._chat_file(new_id)
        raw = storage._read_json(path)
        if not raw:
            raise ReplaceError(f"No conversation found with id {new_id!r}.")
        for key in (chat_spawn.SPAWNED_BY_FIELD, CHILD_FIELD):
            if old[1].get(key):
                raw[key] = old[1][key]
            else:
                raw.pop(key, None)
        now = int(time.time() * 1000)
        raw["_version"] = max(now, int(raw.get("_version") or 0) + 1)
        storage._write_json(path, raw)
    return str(raw.get("title") or "untitled")


async def replace(old_id: str, new_id: str, *, caller: Optional[str] = None) -> Dict[str, Any]:
    """``new_id`` takes ``old_id``'s place in its supervised tree: it is the
    conversation its parent waits on, the one that is restarted or reminded,
    the one whose report counts, and the one ``old_id``'s own children
    report to.  ``old_id`` is no longer followed (its turn is not stopped).
    Its restart budget starts again.  Raises ``ReplaceError``."""
    from app.utils import chat_spawn
    from app.utils import spawn_join as sj
    old_id = sj._current((old_id or "").strip())
    new_id = (new_id or "").strip()

    def check() -> str:
        nodes = _nodes()
        if not new_id or new_id == old_id:
            raise ReplaceError("replacement_id must name a different conversation.")
        if old_id not in nodes:
            raise ReplaceError(
                "That conversation is not waited on in a supervised tree (it may have "
                "reported or been given up on already, or its tree has closed). Post "
                "directly to the conversation that needs the result instead.")
        root_id = sj.root_of(old_id)
        if caller and caller not in (old_id, new_id) and not (
                caller in nodes and sj.root_of(caller) == root_id):
            raise ReplaceError("Only a conversation in that tree, or the replacement "
                               "itself, may do this.")
        own = sj._joins.get(old_id)
        if new_id in nodes and not (own is not None and new_id in own.children):
            raise ReplaceError("The replacement already has a place in a supervised tree.")
        above = next((j for j in sj._joins.values() if old_id in j.children), None)
        if above is not None and above.children[old_id].reported:
            raise ReplaceError("That conversation has already reported; there is nothing "
                               "left to take over.")
        return root_id

    check()
    title = await asyncio.to_thread(_replace_records, old_id, new_id)
    root_id = check()                      # a pass may have run meanwhile

    # The replacement was one of old's own children: it leaves that join,
    # and what is left of the join becomes its own.
    own = sj._joins.get(old_id)
    if own is not None and new_id in own.children:
        del own.children[new_id]
        mine = sj._joins.get(new_id)
        if mine is not None:
            mine.children.update(own.children)
            own.children.clear()
        if not own.children:
            sj._joins.pop(old_id, None)
    for join in sj._joins.values():
        child = join.children.get(old_id)
        if child is not None:              # a fresh start for the replacement
            child.failed, child.reason, child.error = False, "", ""
            child.pokes, child.since, child.last_cause = 0, None, ""
            child.busy, child.resumes, child.started = [], 0, True
    sj.transfer(old_id, new_id, title)
    chat_spawn.transfer_root(old_id, new_id)
    root_id = new_id if root_id == old_id else root_id
    root = _roots.get(root_id)
    if root is not None:
        root.failed = [f for f in root.failed if f.get("id") != old_id]
        if root_id == new_id:
            root.pokes, root.since, root.busy = 0, None, []
    save(root_id)
    _log(root_id, "replaced", node=old_id, by=new_id, caller=caller or "")
    if _auto:
        request_pass()
    above = next((j.parent_id for j in sj._joins.values() if new_id in j.children), None)
    waits = sj._joins.get(new_id)
    return {
        "replaced": old_id, "by": new_id, "root": root_id, "reportsTo": above,
        "waitingOn": list(waits.children) if waits is not None else [],
        "message": (
            f"\u201c{title}\u201d now holds that place in the tree. "
            + ("Its report goes to the conversation that was waiting: "
               'chat_post(chat_id="parent", mode="context") from it. ' if above else
               "It is the top of the tree: its answer is the run's result. ")
            + (f"{len(waits.children)} child conversation(s) now report to it. "
               if waits is not None else "")
            + "It is restarted or reminded if its turn ends without that; the "
              "conversation it replaced is no longer followed."),
    }


# ── re-arming nodes that were given up on ─────────────────────────────────

class RetryError(RuntimeError):
    """Nothing could be retried; nothing was changed."""


def _rearm(child: Any) -> None:
    child.failed, child.reason, child.error = False, "", ""
    child.pokes, child.probes, child.since, child.last_cause = 0, 0, None, ""
    child.busy, child.resumes, child.started = [], 0, True


def _spawner_sync(conversation_id: str) -> str:
    from app.utils import chat_spawn
    loaded = chat_spawn._load(conversation_id)
    up = loaded[1].get(chat_spawn.SPAWNED_BY_FIELD) if loaded else None
    return str(up) if isinstance(up, str) and up else ""


async def retry(conversation_id: str, node_ids: Optional[List[str]] = None, *,
                caller: Optional[str] = None) -> Dict[str, Any]:
    """Re-arm the failed nodes of a tree, in place.  ``conversation_id`` is
    any conversation of the tree or one failed node; ``node_ids`` narrows
    it.  Each node's budget starts again and the next pass restarts it.  A
    node whose parent has already been resumed without it is waited on by
    that parent again, so the parent is woken once more when it reports.
    Raises ``RetryError`` when no tree is found.

    Given-up was terminal before this: ``replace`` refuses a failed node and
    ``adopt`` re-arms one only when its parent's join has closed, so a
    branch lost to an outage under a still-waiting parent had no supervised
    way back (reported 2026-12-01)."""
    from collections import OrderedDict
    from app.utils import chat_spawn
    from app.utils import spawn_join as sj
    cid = sj._current((conversation_id or "").strip())
    root_id = sj.root_of(cid)
    if root_id not in _roots:
        root_id = next((r for r, rt in _roots.items()
                        if any(f.get("id") == cid for f in rt.failed)), "")
    if not root_id:
        raise RetryError("That conversation is not in a supervised tree (its tree may have "
                         "closed; adopt it first).")
    root = _roots[root_id]
    wanted = {sj._current(n) for n in (node_ids or []) if n}
    rearmed: List[str] = []
    for join in sj._joins.values():
        if join.root_id != root_id:
            continue
        for nid, child in join.children.items():
            if child.failed and (not wanted or nid in wanted):
                _rearm(child)
                rearmed.append(nid)
    in_joins = {nid for j in sj._joins.values() if j.root_id == root_id for nid in j.children}
    for f in list(root.failed):
        nid = str(f.get("id") or "")
        if (not nid or nid == root_id or nid in in_joins or nid in rearmed
                or (wanted and nid not in wanted)):
            continue
        parent = str(f.get("parent") or "") or await asyncio.to_thread(_spawner_sync, nid)
        if not parent:
            continue
        parent = sj._current(parent)
        join = sj._joins.get(parent)
        if join is None:
            join = sj._joins[parent] = sj._Join(parent, OrderedDict(), root_id=root_id,
                                                mode=sj.turn_mode(parent))
        join.children[nid] = sj._Child(title=str(f.get("title") or "untitled"))
        chat_spawn.restore_tree(root_id, [nid])
        rearmed.append(nid)
    not_found = sorted(wanted - set(rearmed))
    if not rearmed:
        raise RetryError("No failed node to retry" + (f": {', '.join(not_found)} are not failed "
                                                     "nodes of that tree." if not_found else "."))
    root.failed = [f for f in root.failed if f.get("id") not in rearmed]
    save(root_id)
    _log(root_id, "retried", nodes=rearmed, caller=caller or "")
    if _auto:
        request_pass()
    return {"root": root_id, "retried": rearmed, "notFound": not_found,
            "message": (f"{len(rearmed)} node(s) re-armed; each is restarted by the next pass "
                        "with a fresh budget, and its parent is resumed again when it reports."
                        + (f" Not failed nodes of this tree: {', '.join(not_found)}."
                           if not_found else ""))}


# ── resuming after an outage ──────────────────────────────────────────────

class ResumeError(RuntimeError):
    """No supervised tree was named; nothing was changed."""


async def resume_outage(conversation_id: Optional[str] = None, *,
                        verify: Optional[Callable[[], Awaitable[Tuple[bool, str]]]] = None,
                        caller: Optional[str] = None,
                        now: Optional[float] = None) -> Dict[str, Any]:
    """A person says the outage is over (credentials renewed).  Check the
    credentials; if they are valid, every node waiting on an outage probe in
    the tree of ``conversation_id`` (every tree when None) is restarted by
    the next pass.  If they are not, nothing is changed and the answer says
    why.  The notice ``_tell_outage`` writes carries a button for this."""
    from app.utils import spawn_join as sj
    now = time.time() if now is None else now
    want = ""
    if conversation_id:
        want = sj.root_of(sj._current(conversation_id.strip()))
        if want not in _roots:
            raise ResumeError("That conversation is not in a supervised tree.")
    waiting = {rid: len(_infra_waiting(rid)) for rid in _roots if not want or rid == want}
    waiting = {rid: n for rid, n in waiting.items() if n}
    total = sum(waiting.values())
    if not total:
        return {"verified": None, "resumed": [], "waiting": 0,
                "message": "No conversation is waiting on an outage; nothing to resume."}
    ok, detail = await (verify or _default_verify)()
    if not ok:
        for rid in waiting:
            _log(rid, "outage_resume_refused", reason=str(detail)[:200], caller=caller or "")
        return {"verified": False, "resumed": [], "waiting": total,
                "message": (f"The credentials are still not valid ({detail}). Nothing was "
                            f"changed; {total} conversation(s) are still waiting. Renew them "
                            "(mwinit) and ask again.")}
    resumed: List[str] = []
    for rid in waiting:
        resumed += _release(rid, now, "asked", caller or "")
    if _auto:
        request_pass()
    return {"verified": True, "resumed": resumed, "waiting": 0, "roots": list(waiting),
            "message": (f"Credentials verified ({detail}). {len(resumed)} waiting "
                        "conversation(s) are restarted by the next pass, within the running "
                        "cap; each carries on from where its turn stopped.")}


# ── stopping a child ──────────────────────────────────────────────────────

class RetireError(RuntimeError):
    """The child was not retired; nothing was changed."""


async def _default_retire_cancel(conversation_id: str) -> bool:
    from app.agents import chat_turn_relay
    return await chat_turn_relay.cancel_turn(conversation_id, RETIRE_REASON)


async def retire(conversation_id: str, *, caller: Optional[str] = None,
                 cancel: Optional[Callable[[str], Awaitable[bool]]] = None) -> Dict[str, Any]:
    """Stop a child's turn and settle it as not delivering: its parent is
    resumed without it and it is never restarted.  For a duplicate (a
    child replaced by another) or work no longer wanted.  The caller must
    be in the same tree.  A pending join of its own is dropped: its
    children are no longer followed.  Raises ``RetireError``."""
    from app.utils import spawn_join as sj
    cid = sj._current((conversation_id or "").strip())
    above = next((j for j in sj._joins.values() if cid in j.children), None)
    if above is None:
        raise RetireError("That conversation is not a child waited on in a supervised tree.")
    root_id = above.root_id
    if caller and caller != cid and not (caller in _nodes() and sj.root_of(caller) == root_id):
        raise RetireError("Only a conversation in that tree may retire one of its children.")
    child = above.children[cid]
    if child.reported:
        raise RetireError("That conversation has already reported; there is nothing to stop.")
    stopped = await (cancel or _default_retire_cancel)(cid)
    own = sj._joins.pop(cid, None)
    who = f"the conversation {caller[:8]}" if caller else "chat_supervise"
    _fail_child(above, cid, child, f"retired by {who}")
    save(root_id)
    _log(root_id, "retired", node=cid, caller=caller or "", stopped=stopped,
         dropped_children=len(own.children) if own else 0)
    if _auto:
        request_pass()
    return {"retired": cid, "root": root_id, "stopped": stopped,
            "droppedChildren": list(own.children) if own else [],
            "message": (f"{'Its turn was stopped and it' if stopped else 'It'} is settled as not "
                        "delivering; its parent is resumed without it and it is not restarted."
                        + (f" {len(own.children)} child conversation(s) of its own are no "
                           "longer followed." if own else ""))}


# ── pausing, resuming and stopping every child of a node ──────────────────

class ChildrenError(RuntimeError):
    """Nothing was paused, resumed or stopped."""


def _is_paused(conversation_id: str) -> bool:
    node, _root = _node_for(conversation_id)
    return bool(getattr(node, "paused", False))


def paused_ids() -> List[str]:
    """Every conversation this process holds paused: children of a join,
    children followed after their report, conversations held as a tree of
    one, and queued children a pause keeps from starting.  For the sidebar,
    which marks a row whose children are paused.  In memory only; sorted."""
    from app.utils import chat_spawn
    from app.utils import spawn_join as sj
    out: Set[str] = set()
    for join in sj._joins.values():
        out.update(cid for cid, c in join.children.items() if c.paused and not c.failed)
    for root_id, root in _roots.items():
        if root.paused:
            out.add(root_id)
        out.update(cid for cid, c in root.aftercare.items() if getattr(c, "paused", False))
    out.update(cid for cid in chat_spawn._held if cid in chat_spawn._queue)
    return sorted(out)


def _under(node_id: str) -> List[Tuple[str, Any, Any]]:
    """Every conversation under ``node_id`` that this process knows of, at
    any depth, parents before their children: ``(id, join, node)``.

    ``join`` is the join that waits on it and ``node`` its entry there.  A
    child followed after its report has a node and no join.  A child nobody
    waits on (spawned without ``report``) has neither: it is known from
    ``chat_spawn.spawned_children`` and can be stopped, not paused."""
    from app.utils import chat_spawn
    from app.utils import spawn_join as sj
    out: List[Tuple[str, Any, Any]] = []
    seen, todo = {node_id}, [node_id]
    while todo:
        pid = todo.pop(0)
        found: List[Tuple[str, Any, Any]] = []
        join = sj._joins.get(pid)
        if join is not None:
            found += [(cid, join, child) for cid, child in join.children.items()]
        for root in _roots.values():
            for cid in (root.addenda.get(pid) or {}).get("children") or []:
                if cid in root.aftercare:
                    found.append((cid, None, root.aftercare[cid]))
        for cid in chat_spawn.spawned_children(pid):
            node, _root = _node_for(cid)
            found.append((cid, None, node if isinstance(node, sj._Child) else None))
        for cid, j, node in found:
            if cid not in seen:
                seen.add(cid)
                out.append((cid, j, node))
                todo.append(cid)
    return out


def _branch(node_id: str, include_self: bool) -> List[Tuple[str, Any, Any]]:
    """``_under(node_id)``, with ``node_id`` itself in front when
    ``include_self``: a row of the tree and everything under it.  The node
    must then be a child some conversation spawned.  Raises
    ``ChildrenError`` when it is not."""
    from app.utils import chat_spawn
    from app.utils import spawn_join as sj
    under = _under(node_id)
    if not include_self:
        return under
    join = next((j for j in sj._joins.values() if node_id in j.children), None)
    node = join.children[node_id] if join is not None else None
    if node is None:
        held, _root = _node_for(node_id)
        node = held if isinstance(held, sj._Child) else None
    if node is None and node_id not in chat_spawn._spawned_parent:
        raise ChildrenError("That conversation is not a child conversation of a tree this "
                            "server is running.")
    return [(node_id, join, node)] + under


def _control_id(conversation_id: Optional[str]) -> str:
    """The conversation a pause, resume or stop acts on.

    The one named, when it has children of its own: the wait line that
    carries the buttons is built from the join under that id.  Otherwise
    the conversation that took over its role.  A conversation whose role
    moved (automatic handoff, replace) and that spawned afterwards has a
    join under its own id; following the alias first found no children and
    every control answered 409 (reported 2026-12-08)."""
    from app.utils import chat_spawn
    from app.utils import spawn_join as sj
    raw = (conversation_id or "").strip()
    if raw in sj._joins or chat_spawn.spawned_children(raw):
        return raw
    return sj._current(raw)


def _check_caller(caller: Optional[str], node_id: str) -> None:
    if not caller or caller in ("user", node_id):
        return
    nodes = _nodes()
    if caller in nodes and node_id in nodes and _root_for(caller) == _root_for(node_id):
        return
    raise ChildrenError("Only that conversation, or one in its supervised tree, may pause, "
                        "resume or stop its children.")


def _by(caller: Optional[str]) -> str:
    return "the user" if not caller or caller == "user" else f"the conversation {caller[:8]}"


def _saved_roots(node_id: str, under: List[Tuple[str, Any, Any]]) -> List[str]:
    roots = {_root_for(node_id)} | {j.root_id for _c, j, _n in under if j is not None}
    for cid, _j, _n in under:
        roots.add(_root_for(cid))
    roots = sorted(r for r in roots if r in _roots)
    for root_id in roots:
        save(root_id)
    return roots


def _record_descendants(node_id: str, storage: Any = None) -> List[str]:
    """Every conversation whose record says it was spawned under
    ``node_id``, at any depth, parents first.  ``storage`` is the project's
    ChatStorage when the caller holds it; otherwise the project is found
    from the record.  Sync; run off the loop."""
    from app.storage.chats import ChatStorage
    from app.utils import chat_spawn
    from app.utils.paths import get_project_dir
    if storage is None:
        loaded = chat_spawn._load(node_id)
        if loaded is None:
            return []
        storage = ChatStorage(get_project_dir(loaded[0]))
    by_parent: Dict[str, List[str]] = {}
    for s in storage.list_summaries():
        parent = getattr(s, "spawnedBy", None)
        if parent:
            by_parent.setdefault(parent, []).append(s.id)
    out: List[str] = []
    seen, todo = {node_id}, [node_id]
    while todo:
        for cid in sorted(by_parent.get(todo.pop(0)) or []):
            if cid not in seen:
                seen.add(cid)
                out.append(cid)
                todo.append(cid)
    return out


async def _recorded_live(node_id: str, under: List[Tuple[str, Any, Any]]
                         ) -> List[Tuple[str, Any, Any]]:
    """Conversations under ``node_id`` that ``under`` does not list and
    that have a turn running or queued, found from the records.

    What this process holds is in memory: after a restart it knows no
    child spawned without ``report``, and a child whose turn the restart
    cut off is resumed outside any tree.  Stop on its parent then answered
    409 "nothing to stop" while it ran (reported 2026-12-08)."""
    from app.utils import chat_spawn
    from app.utils import spawn_join as sj
    try:
        recorded = await asyncio.to_thread(_record_descendants, node_id)
    except Exception as exc:  # noqa: BLE001 -- what memory holds is still stopped
        logger.debug(f"🧭 SUPERVISOR: could not read the children of {node_id[:8]}: {exc!r}")
        return []
    known = {node_id} | {nid for nid, _j, _n in under}
    live = set(sj._default_active()) | set(chat_spawn._queue)
    out: List[Tuple[str, Any, Any]] = []
    for nid in recorded:
        if nid in known or nid not in live:
            continue
        node, _root = _node_for(nid)
        out.append((nid, None, node if isinstance(node, sj._Child) else None))
    return out


async def _default_pause_cancel(conversation_id: str) -> bool:
    from app.agents import chat_turn_relay
    return await chat_turn_relay.cancel_turn(conversation_id, PAUSE_REASON)


async def _default_stop_cancel(conversation_id: str) -> bool:
    from app.agents import chat_turn_relay
    return await chat_turn_relay.cancel_turn(conversation_id, STOP_REASON)


async def _cancel_all(stop: Callable[[str], Awaitable[bool]], ids: List[str]) -> List[bool]:
    """Cancel the turns of ``ids`` together; whether each had one running.
    A cancel that raises counts as not cut."""
    if not ids:
        return []
    results = await asyncio.gather(*(stop(nid) for nid in ids), return_exceptions=True)
    out: List[bool] = []
    for nid, r in zip(ids, results):
        if isinstance(r, BaseException):
            logger.warning(f"🧭 SUPERVISOR: could not cancel the turn of {nid[:8]}: {r!r}")
            out.append(False)
        else:
            out.append(bool(r))
    return out


async def pause_children(conversation_id: str, *, caller: Optional[str] = None,
                         cancel: Optional[Callable[[str], Awaitable[bool]]] = None,
                         include_self: bool = False) -> Dict[str, Any]:
    """Hold every conversation under ``conversation_id``, at any depth;
    with ``include_self`` that conversation too (a row of the tree and what
    is under it).

    A running turn is cancelled (recorded "interrupted"); a queued child
    keeps its place and is not started; nothing held is restarted, reminded
    or resumed with its children's reports.  The conversation itself goes on
    waiting for them.  ``resume_children`` lifts the hold: each turn that
    was cut off is carried on at once from its record, with no restart
    counted.  Background jobs and Task Card runs a child started are left
    running.  Only supervised children can be held; one nobody waits on is
    listed in ``notPaused``.  Raises ``ChildrenError``."""
    from app.utils import chat_spawn
    from app.utils import spawn_join as sj
    cid = _control_id(conversation_id)
    _check_caller(caller, cid)
    under = _branch(cid, include_self)
    can = [(nid, node) for nid, _j, node in under
           if node is not None and not node.failed and node.after != "done"]
    # Children no join waits on (spawned without ``report``, or resumed
    # outside any tree after a restart), with a turn running or queued.
    # Stop reached them and pause did not: Pause answered "nothing to
    # pause" on a parent whose children were all processing (2026-12-20).
    # Also a child whose node is settled (given up on, stopped, or done
    # after its report) and that has a turn running all the same: the tree
    # shows it "running" (spawn_join.child_state reads the turn first), and
    # it was neither in ``can`` nor counted here, so a parent whose children
    # were all such answered "nothing to pause" (2026-12-21).
    live = set(sj._default_active())
    held_as_node = {nid for nid, _node in can}
    loose = [nid for nid, _j, _node in under
             if nid not in held_as_node and (nid in live or nid in chat_spawn._queue)]
    stop = cancel or _default_pause_cancel
    paused: List[str] = []
    cut: List[str] = []
    not_paused: List[str] = []
    # What this process holds is marked and held first, with no await in
    # between, and its turns are then cancelled together.  On a server busy
    # with a hundred children every await waits for the loop and the record
    # scan waits for a worker thread: done one child at a time, behind the
    # scan, the pause took 19 s to reach the last child (2026-12-21).
    fresh = [(nid, node) for nid, node in can if not node.paused]
    for _nid, node in fresh:
        node.paused = True
    chat_spawn.hold([nid for nid, _node in fresh])
    for (nid, node), was_cut in zip(fresh, await _cancel_all(stop, [n for n, _x in fresh])):
        paused.append(nid)
        if was_cut:
            node.pause_cut = True
            cut.append(nid)

    async def cut_loose(ids: List[str]) -> None:
        queued = {nid for nid in ids if nid in chat_spawn._queue}
        chat_spawn.hold(ids)
        for nid, was_cut in zip(ids, await _cancel_all(stop, ids)):
            if was_cut:
                # Held as a tree of one, as a turn cut off by a server stop
                # is (note_shutdown): resume carries it on, nothing counted.
                held = _roots.get(nid)
                if held is None:
                    held = _roots[nid] = _Root(nid, resumed=True, checked=True, lone=True)
                held.paused, held.pause_cut, held.since = True, True, None
                save(nid)
                _log(nid, "paused_unwaited", node=nid, under=cid, caller=caller or "")
                paused.append(nid)
                cut.append(nid)
            elif nid in queued:
                paused.append(nid)
            else:
                chat_spawn.release([nid])
                if nid in set(sj._default_active()):
                    not_paused.append(nid)

    await cut_loose(loose)
    # Last, what only the records know: the scan runs on a worker thread.
    more = [nid for nid, _j, _n in await _recorded_live(cid, under) if nid not in loose]
    await cut_loose(more)
    loose += more
    if not can and not loose:
        raise ChildrenError("No conversation under that one has a turn running or queued, "
                            "and none is waited on; there is nothing to pause.")
    if not paused and not_paused:
        raise ChildrenError(f"{len(not_paused)} running conversation(s) under that one could "
                            "not be paused: their turns did not stop. Stop them instead.")
    if _auto or loose:
        ensure_loop()                      # the passes carry them on after Resume
    for root_id in _saved_roots(cid, under):
        _log(root_id, "branch_paused" if include_self else "children_paused", node=cid,
             caller=caller or "", paused=len(paused),
             turns_cut=len(cut))
    return {"node": cid, "paused": paused, "turnsCut": cut, "notPaused": not_paused,
            "message": (f"{len(paused)} child conversation(s) paused; {len(cut)} running "
                        "turn(s) were cut off and are carried on when the pause is lifted "
                        "(action 'resume_children'). Background jobs and Task Card runs they "
                        "started are left running."
                        + (f" {len(not_paused)} running child(ren) could not be paused "
                           "(their turns did not stop); stop them instead."
                           if not_paused else ""))}


async def _paused_unwaited(node_id: str, under: List[Tuple[str, Any, Any]]) -> List[str]:
    """Conversations under ``node_id`` that a pause holds as a tree of
    their own (``_Root.paused``).  Their turns are not running, so they are
    found from what is in memory and from the records."""
    ids = [nid for nid, _j, _n in under]
    try:
        ids += await asyncio.to_thread(_record_descendants, node_id)
    except Exception as exc:  # noqa: BLE001 -- what memory holds is still found
        logger.debug(f"🧭 SUPERVISOR: could not read the children of {node_id[:8]}: {exc!r}")
    out: List[str] = []
    for nid in ids:
        root = _roots.get(nid)
        if root is not None and root.paused and nid not in out:
            out.append(nid)
    return out


async def resume_children(conversation_id: str, *, caller: Optional[str] = None,
                          include_self: bool = False) -> Dict[str, Any]:
    """Lift ``pause_children`` for every conversation under
    ``conversation_id`` (and for it, with ``include_self``).  The next pass
    carries on each turn the pause cut off and the start queue takes up the
    held children again."""
    from app.utils import chat_spawn
    from app.utils import spawn_join as sj
    cid = _control_id(conversation_id)
    _check_caller(caller, cid)
    under = _branch(cid, include_self)
    resumed: List[str] = []
    for nid, _j, node in under:
        if node is not None and node.paused:
            node.paused, node.since = False, None
            resumed.append(nid)
    for nid in await _paused_unwaited(cid, under):
        held = _roots[nid]
        held.paused, held.since = False, None
        save(nid)
        _log(nid, "resumed_unwaited", node=nid, under=cid, caller=caller or "")
        resumed.append(nid)
    held_queued = [nid for nid, _j, _node in under if nid in chat_spawn._held]
    chat_spawn.release([nid for nid, _j, _n in under])
    resumed += [nid for nid in held_queued if nid not in resumed]
    if not resumed:
        raise ChildrenError("No child conversation under that one is paused.")
    ensure_loop()
    for root_id in _saved_roots(cid, under):
        _log(root_id, "branch_resumed" if include_self else "children_resumed", node=cid,
             caller=caller or "", resumed=len(resumed))
    if _auto:
        request_pass()
    return {"node": cid, "resumed": resumed,
            "message": (f"{len(resumed)} child conversation(s) are no longer paused; each "
                        "carries on from where it stopped on the next pass, within the "
                        "running cap.")}


async def stop_children(conversation_id: str, *, caller: Optional[str] = None,
                        cancel: Optional[Callable[[str], Awaitable[bool]]] = None,
                        include_self: bool = False, reason: Optional[str] = None
                        ) -> Dict[str, Any]:
    """Stop every conversation under ``conversation_id``, at any depth, for
    good: running turns are cancelled, queued children are never started,
    and each child that had not reported is settled as "stopped by …", so
    nothing restarts it.  ``conversation_id`` itself is then resumed with a
    notice that says which children were stopped and that they are not to
    be replaced.  With ``include_self`` that conversation is stopped too,
    and it is its parent that is resumed with the notice.  Children nobody waits on are stopped too.  Background jobs
    and Task Card runs a child started are left running (``leftRunning``).
    ``retry`` re-arms a stopped child.  Raises ``ChildrenError``."""
    from app.utils import chat_spawn
    from app.utils import spawn_join as sj
    cid = _control_id(conversation_id)
    _check_caller(caller, cid)
    under = _branch(cid, include_self)
    under = under + await _recorded_live(cid, under)
    # Children a pause holds as trees of their own are stopped for good:
    # the hold is dropped and nothing carries their turn on.
    known = {nid for nid, _j, _n in under}
    for nid in await _paused_unwaited(cid, under):
        held = _roots[nid]
        held.paused = held.pause_cut = False
        if held.lone:
            await _close(nid, "stopped while paused")
        else:
            save(nid)
        if nid not in known:
            under.append((nid, None, None))
    if not under:
        raise ChildrenError("That conversation has no child conversations running, queued "
                            "or waited on in this server; there is nothing to stop.")
    ids = [nid for nid, _j, _n in under]
    dequeued = chat_spawn.dequeue(ids)
    stop = cancel or _default_stop_cancel
    stopped: List[str] = []
    settled: List[str] = []
    left: Dict[str, List[str]] = {}
    reason = reason or f"stopped by {_by(caller)}"
    for nid, join, node in under:
        if await stop(nid):
            stopped.append(nid)
        if node is None:
            continue
        node.paused = node.pause_cut = node.queued = False
        if node.busy:
            left[nid] = list(node.busy)
        if node.reported:
            node.after, node.since = "done", None
        elif join is not None and not node.failed:
            _fail_child(join, nid, node, reason)
            settled.append(nid)
    # Nothing under a stopped child is waited on or followed any more.
    roots = _saved_roots(cid, under)
    for nid in ids:
        sj._joins.pop(nid, None)
        for root in _roots.values():
            root.aftercare.pop(nid, None)
            root.addenda.pop(nid, None)
    for root_id in roots:
        save(root_id)
        _log(root_id, "branch_stopped" if include_self else "children_stopped", node=cid,
             caller=caller or "", children=len(ids),
             turns_stopped=len(stopped), dequeued=len(dequeued))
    if _auto:
        request_pass()
    return {"node": cid, "children": ids, "stopped": stopped, "dequeued": dequeued,
            "settled": settled, "leftRunning": left,
            "message": (f"{len(ids)} child conversation(s) stopped: {len(stopped)} running "
                        f"turn(s) cancelled, {len(dequeued)} queued start(s) dropped. None is "
                        "restarted."
                        + (" The conversation is resumed with a notice of what was stopped."
                           if settled else "")
                        + (f" Background work left running: "
                           f"{', '.join(w for ws in left.values() for w in ws)}."
                           if left else ""))}


# ── deleting a branch ─────────────────────────────────────────────────────

# How long delete_branch waits for the turns it cancelled to unwind before
# it deletes their records.  A turn that saves afterwards finds no record
# and writes nothing (ServerTurnWriter never creates one).
DELETE_WAIT_S = 5.0


def _delete_records(ids: List[str]) -> List[str]:
    """Delete the conversation records; returns the ids that existed.
    Sync; run off the loop."""
    from app.storage.chats import ChatStorage
    from app.utils import chat_spawn
    from app.utils.paths import get_project_dir
    gone: List[str] = []
    for cid in ids:
        loaded = chat_spawn._load(cid)
        if loaded is None:
            continue
        try:
            if ChatStorage(get_project_dir(loaded[0])).delete(cid):
                gone.append(cid)
        except Exception as exc:  # noqa: BLE001 -- the others are still deleted
            logger.warning(f"🧭 SUPERVISOR: could not delete {cid[:8]}: {exc!r}")
    return gone


async def delete_branch(conversation_id: str, *, caller: Optional[str] = None,
                        cancel: Optional[Callable[[str], Awaitable[bool]]] = None
                        ) -> Dict[str, Any]:
    """Stop a child conversation and everything under it
    (``stop_children(include_self=True)``), then delete their records.  Its
    parent is resumed without it.  A report it had already posted stays in
    its parent's transcript.  For a person only: no tool reaches this.
    Raises ``ChildrenError``."""
    from app.utils import chat_spawn
    from app.utils import spawn_join as sj
    res = await stop_children(conversation_id, caller=caller, cancel=cancel, include_self=True,
                              reason=f"stopped by {_by(caller)} and deleted")
    ids = list(res["children"])
    # What was stopped is what this process holds plus what is running.  A
    # child that finished and is in no tree here (spawned without report,
    # or before a restart) is in neither, and was left behind with a
    # branchedFrom that points at nothing (reported 2026-12-08).
    try:
        recorded = await asyncio.to_thread(_record_descendants, res["node"])
    except Exception as exc:  # noqa: BLE001 -- what was stopped is still deleted
        logger.warning(f"🧭 SUPERVISOR: could not list the records under "
                       f"{res['node'][:8]}: {exc!r}")
        recorded = []
    ids += [nid for nid in recorded if nid not in ids]
    deadline = time.monotonic() + DELETE_WAIT_S
    while time.monotonic() < deadline and set(ids) & set(sj._default_active()):
        await asyncio.sleep(0.05)
    deleted = await asyncio.to_thread(_delete_records, ids)
    for nid in ids:
        chat_spawn._spawned_parent.pop(nid, None)
        chat_spawn._spawned_root.pop(nid, None)
    for root_id in sorted({_root_for(res["node"])} & set(_roots)):
        _log(root_id, "branch_deleted", node=res["node"], caller=caller or "",
             deleted=len(deleted))
    return {**res, "deleted": deleted,
            "message": (f"{len(deleted)} conversation(s) stopped and deleted. A report one of "
                        "them had already posted stays in its parent's transcript.")}


def _cascade_ids(node_id: str, storage: Any) -> Optional[List[str]]:
    """The records deleted with ``node_id``: every conversation spawned
    under it, at any depth.  None when nothing is to be cascaded: there is
    no such record, or ``node_id`` was handed off to a conversation that
    still exists (its children report to the continuation now, and deleting
    a superseded segment must not take them).  Sync; run off the loop."""
    raw = storage._read_json(storage._chat_file(node_id))
    if not raw:
        return None                     # no such record: nothing is cascaded
    nxt = raw.get("handedOffTo")
    if isinstance(nxt, str) and nxt and nxt != node_id and storage._chat_file(nxt).exists():
        return None
    return _record_descendants(node_id, storage)


def _delete_from(storage: Any, ids: List[str]) -> List[str]:
    """Delete ``ids`` from one project; returns those that existed.  Sync."""
    gone: List[str] = []
    for cid in ids:
        try:
            if storage.delete(cid):
                gone.append(cid)
        except Exception as exc:  # noqa: BLE001 -- the others are still deleted
            logger.warning(f"🧭 SUPERVISOR: could not delete {cid[:8]}: {exc!r}")
    return gone


def _kill_jobs_of(ids: List[str]) -> List[str]:
    """Kill the running managed jobs the conversations ``ids`` started;
    returns the job ids killed.  A conversation deleted alone because it
    was handed off is not passed here: its continuation may be waiting on
    its jobs.  Sync (a kill waits for the process group); run off the loop."""
    from app.utils import chat_spawn
    from app.utils.paths import get_ziya_home
    killed: List[str] = []
    try:
        from app.jobs.manager import get_job_manager
        from app.storage.projects import ProjectStorage
        manager = get_job_manager()
        projects = ProjectStorage(get_ziya_home())
        scanned: Set[str] = set()
        for nid in ids:
            loaded = chat_spawn._load(nid)
            root = getattr(projects.get(loaded[0]), "path", None) if loaded else None
            if root and root not in scanned:
                scanned.add(root)
                manager.scan(root)         # a job another server started is on disk
            killed += manager.kill_owned({"conversation_id": nid}, "conversation_deleted")
    except Exception as exc:  # noqa: BLE001 -- the conversations are still deleted
        logger.warning(f"🧭 SUPERVISOR: could not kill the jobs of deleted conversations: {exc!r}")
    if killed:
        logger.info(f"🧭 SUPERVISOR: killed {len(killed)} job(s) of deleted conversation(s)")
    return killed


async def delete_tree(conversation_id: str, storage: Any, *,
                      cancel: Optional[Callable[[str], Awaitable[bool]]] = None
                      ) -> List[str]:
    """Delete a conversation and every conversation spawned under it, at
    any depth: what the conversation delete endpoint does.  Returns the ids
    deleted, ``conversation_id`` first when its record existed.

    The descendants come from the records (``spawnedBy``), so a child that
    finished long ago, or that this server never held in a tree, goes too.
    Before this only the named record was deleted and its children were
    drawn at the top of the sidebar, their ``branchedFrom`` pointing at
    nothing (reported 2026-12-08).  Forks and handoff continuations of the
    conversation are not spawned by it and are kept.

    Anything under it that is running or queued is stopped first.  A child
    in a tree is stopped as ``delete_branch`` does, so its parent is resumed
    without it; a conversation nobody waits on is dropped from supervision
    so nothing resumes it.  A conversation that was handed off, or whose
    role another one took over, is deleted alone."""
    from app.utils import chat_spawn
    from app.utils import spawn_join as sj
    cid = (conversation_id or "").strip()
    recorded = await asyncio.to_thread(_cascade_ids, cid, storage)
    ids: List[str] = list(recorded or [])
    if recorded is not None and _control_id(cid) == cid:
        reason = "stopped by the user and deleted"
        res: Optional[Dict[str, Any]] = None
        try:
            res = await stop_children(cid, caller="user", cancel=cancel,
                                      include_self=True, reason=reason)
        except ChildrenError:
            # Not a child of a tree here: nobody is resumed without it.
            try:
                res = await stop_children(cid, caller="user", cancel=cancel, reason=reason)
            except ChildrenError:
                pass
            sj._joins.pop(cid, None)
            if _roots.pop(cid, None) is not None:
                for parent_id in [p for p, j in sj._joins.items() if j.root_id == cid]:
                    sj._joins.pop(parent_id, None)
                try:
                    _state_path(cid).unlink(missing_ok=True)
                except OSError:
                    pass
        if res is not None:
            ids += [nid for nid in res["children"] if nid != cid and nid not in ids]
        deadline = time.monotonic() + DELETE_WAIT_S
        while time.monotonic() < deadline and set(ids + [cid]) & set(sj._default_active()):
            await asyncio.sleep(0.05)
    if recorded is not None:
        # design/job-runner.md, Ownership: a deleted conversation's jobs are
        # killed.  Nothing did (2026-12-24: greps ran for hours after their
        # conversations were gone).  Before the records go: a job's project
        # is found from its conversation's record.
        await asyncio.to_thread(_kill_jobs_of, [cid] + ids)
    deleted = await asyncio.to_thread(_delete_from, storage, [cid] + ids)
    for nid in [cid] + ids:
        chat_spawn._spawned_parent.pop(nid, None)
        chat_spawn._spawned_root.pop(nid, None)
    for root_id in sorted({_root_for(cid)} & set(_roots)):
        _log(root_id, "tree_deleted", node=cid, deleted=len(deleted))
    return deleted


def _handed_off_to(conversation_id: str) -> str:
    """The conversation ``conversation_id`` was handed off to, or "".
    Sync; run off the loop."""
    from app.utils import chat_spawn
    loaded = chat_spawn._load(conversation_id)
    nxt = loaded[1].get("handedOffTo") if loaded else None
    if not isinstance(nxt, str) or not nxt or nxt == conversation_id:
        return ""
    return nxt if chat_spawn._load(nxt) is not None else ""


def _took_over_text(old_id: str, res: Dict[str, Any]) -> str:
    from app.utils.ziya_links import chat_link
    lines = [f"{NOTICE_PREFIX}: this conversation has taken over a place in an unattended "
             "run. The user did not type this.]",
             f"It continues {chat_link(old_id)} by handoff, and that conversation's "
             "responsibilities are now this one's."]
    if res.get("reportsTo"):
        lines.append("The conversation that started it is waiting for the result: when the "
                     'assignment is finished, post it with chat_post(chat_id="parent", '
                     'mode="context").')
    else:
        lines.append("It was the top of the run: the answer given here is the run's result.")
    if res.get("waitingOn"):
        lines.append(f"{len(res['waitingOn'])} child conversation(s) now report here, and "
                     "this conversation is resumed when they have finished. A report that "
                     "arrived before the handoff is a post in the previous conversation.")
    return "\n".join(lines)


async def _follow_handoffs(active: Set[str]) -> List[str]:
    """A node that was handed off (by a person or by the harness) is
    replaced by its continuation.  Returns the continuations."""
    from app.utils import spawn_join as sj
    followed: List[str] = []
    for cid in list(_nodes()):
        if cid in active or cid in _not_followed:
            continue
        nxt = await asyncio.to_thread(_handed_off_to, cid)
        if not nxt:
            continue
        if sj._current(cid) == nxt:
            # Already followed (an adopt resolved the root through this
            # handoff): nothing to move, and not an error to log every pass.
            _not_followed.add(cid)
            continue
        try:
            res = await replace(cid, nxt)
        except ReplaceError as exc:
            _not_followed.add(cid)
            _log(sj.root_of(cid), "handoff_not_followed", node=cid, to=nxt, why=str(exc)[:200])
            continue
        followed.append(nxt)
        _log(res["root"], "followed_handoff", node=cid, to=nxt)
        try:
            await asyncio.to_thread(sj._write_notice, nxt, _took_over_text(cid, res),
                                    title=NOTICE_TITLE, flag=NOTICE_FLAG)
        except Exception as exc:  # noqa: BLE001 -- the place has moved regardless
            logger.debug(f"🧭 SUPERVISOR: could not tell {nxt[:8]} it took over: {exc!r}")
    return followed


async def _recover_reports() -> List[str]:
    """Each node that continues another conversation is given, once, the
    reports left behind in the segments before it
    (auto_handoff.recover_stranded).  Returns the nodes that received any."""
    from app.utils import auto_handoff
    from app.utils import spawn_join as sj
    got: List[str] = []
    for cid in sorted(_nodes() - _reports_checked):
        _reports_checked.add(cid)
        try:
            res = await asyncio.to_thread(auto_handoff.recover_stranded, cid)
        except Exception as exc:  # noqa: BLE001 -- the pass carries on
            logger.warning(f"🧭 SUPERVISOR: report recovery failed for {cid[:8]}: {exc!r}")
            continue
        if res.get("carried") or res.get("located"):
            got.append(cid)
            _log(sj.root_of(cid), "reports_recovered", node=cid,
                 carried=res.get("carried", 0), located=res.get("located", 0))
    return got


# ── adopting a tree that was never supervised ─────────────────────────────

class AdoptError(RuntimeError):
    """The tree cannot be adopted; nothing was changed."""


def _live_sync(conversation_id: str) -> str:
    """The conversation that holds ``conversation_id``'s role now: through
    automatic handoffs on the records, replacements in memory
    (``sj._current``) and handoffs a person committed (``handedOffTo``), in
    any order and however many.  Sync; run off the loop.

    ``chat_post`` follows only the first two: a handoff the user committed
    leaves the source as the conversation its children report to.  A
    supervised tree follows all three (``_follow_handoffs``), and adopt must
    agree with it, or the adopted tree is rooted at a conversation that can
    no longer run beside the one the handoff made (reported 2026-12-01: two
    overlapping trees, the second rooted at a predecessor over its context
    limit, whose handoff then could not be followed)."""
    from app.utils import chat_post
    from app.utils import spawn_join as sj
    cur, seen = conversation_id, set()
    while cur not in seen and len(seen) < 100:
        seen.add(cur)
        nxt = sj._current(chat_post._follow_auto_handoff(cur))
        if nxt == cur:
            nxt = _handed_off_to(cur)
        if not nxt or nxt == cur:
            break
        cur = nxt
    return cur


def _inherit_parentage(old_id: str, new_id: str) -> None:
    """A person-committed handoff copies no ``spawnedBy``; give the
    continuation its source's so ``chat_post(chat_id="parent")`` from it
    reaches the waiting conversation.  Sync; run off the loop."""
    from app.utils import chat_spawn
    old, new = chat_spawn._load(old_id), chat_spawn._load(new_id)
    if (old and new and old[1].get(chat_spawn.SPAWNED_BY_FIELD)
            and not new[1].get(chat_spawn.SPAWNED_BY_FIELD)):
        _replace_records(old_id, new_id)


def _adopt_scan(conversation_id: str) -> Tuple[str, List[Tuple[str, List[Dict[str, Any]]]],
                                              List[Tuple[str, str]]]:
    """``(root_id, [(parent_id, [{id, title, reported}])], takeovers)``,
    parents before their descendants; ``takeovers`` are the
    ``(source, continuation)`` pairs of person-committed handoffs the scan
    resolved through.  Sync; run off the loop."""
    from app.storage.chats import ChatStorage
    from app.utils import chat_post, chat_spawn
    from app.utils.paths import get_project_dir

    loaded = chat_spawn._load(conversation_id)
    if loaded is None:
        raise AdoptError(f"No conversation found with id {conversation_id!r}.")
    seen: Set[str] = set()
    while loaded[1].get("id") not in seen:
        seen.add(loaded[1].get("id"))
        rec = loaded[1]
        up = rec.get("spawnedBy")
        if not up and rec.get("branchedFrom"):
            # A handoff continuation has no spawnedBy of its own; the tree
            # is its source's.  Recognised by its own lineageKind or by the
            # source naming it as the continuation.
            cand = chat_spawn._load(str(rec["branchedFrom"]))
            if cand is not None and (rec.get("lineageKind") == "handoff"
                                     or cand[1].get("handedOffTo") == rec.get("id")):
                loaded = cand
                continue
        above = chat_spawn._load(str(up)) if up else None
        if above is None:
            break
        loaded = above
    project_id, top = loaded
    from app.utils import spawn_join as sj
    takeovers: List[Tuple[str, str]] = []

    def live(cid: str) -> str:
        out = _live_sync(cid)
        if out != cid and sj._current(chat_post._follow_auto_handoff(cid)) != out:
            takeovers.append((cid, out))
        return out
    root_id = live(top["id"])

    by_parent: Dict[str, List[Any]] = {}
    for s in ChatStorage(get_project_dir(project_id)).list_summaries():
        parent = getattr(s, "spawnedBy", None)
        if parent:
            by_parent.setdefault(parent, []).append(s)

    def reporters(*ids: str) -> Set[str]:
        out: Set[str] = set()
        for cid in ids:
            rec = chat_spawn._load(cid)
            for m in (rec[1].get("messages") or []) if rec else []:
                post = m.get("peerPost") if isinstance(m, dict) else None
                if isinstance(post, dict) and not m.get("spawnJoin") and not m.get(NOTICE_FLAG):
                    out.add(str(post.get("fromChatId")))
        return out

    plan: List[Tuple[str, List[Dict[str, Any]]]] = []
    queue, done = [top["id"]], set()
    while queue:
        raw_parent = queue.pop(0)
        if raw_parent in done:
            continue
        done.add(raw_parent)
        kids = sorted(by_parent.get(raw_parent) or [],
                      key=lambda s: (getattr(s, "createdAt", 0) or 0, s.id))
        if not kids:
            continue
        owner = live(raw_parent)
        posted = reporters(*{raw_parent, owner})
        entries = []
        for s in kids:
            queue.append(s.id)
            current = chat_post._follow_auto_handoff(s.id)
            if current != s.id:
                continue                   # handed off: its continuation is listed too
            rec = chat_spawn._load(s.id)
            auto = ((rec[1].get("handoff") or {}).get("auto") or {}) if rec else {}
            sources = {s.id, str(auto.get("sourceId") or "")}
            entries.append({"id": s.id, "title": getattr(s, "title", None) or "untitled",
                            "reported": bool(sources & posted)})
        if entries:
            plan.append((owner, entries))
    if not plan:
        raise AdoptError("That conversation has no spawned children to supervise.")
    seen_pairs: Set[Tuple[str, str]] = set()
    takeovers = [p for p in takeovers if not (p in seen_pairs or seen_pairs.add(p))]
    return root_id, plan, takeovers


async def adopt(conversation_id: str) -> Dict[str, Any]:
    """Supervise an existing tree.  Its joins are rebuilt from ``spawnedBy``
    and every child is treated as owing its parent a report; one that
    already posted to its parent counts as having reported.

    A tree that is already supervised is not refused: children the tree
    does not hold yet (spawned without ``report=true`` after the join was
    made, say) are added to it, and the answer says what was added.  A
    node the tree holds, failed or not, is left as it is: ``retry`` is the
    action for a given-up node."""
    from collections import OrderedDict
    from app.utils import spawn_join as sj
    root_id, plan, takeovers = await asyncio.to_thread(
        _adopt_scan, (conversation_id or "").strip())
    merged = root_id in _roots
    for old, new in takeovers:
        # The tree is rooted where the role is; a child's report to its
        # recorded parent is counted for the continuation.
        sj._aliases.setdefault(old, new)
        try:
            await asyncio.to_thread(_inherit_parentage, old, new)
        except Exception as exc:  # noqa: BLE001 -- the alias alone makes reports count
            logger.debug(f"🧭 SUPERVISOR: could not give {new[:8]} {old[:8]}'s parentage: {exc!r}")
        _not_followed.add(old)
    added = reported = 0
    for parent_id, kids in plan:
        join = sj._joins.get(parent_id)
        if join is None:
            join = sj._joins[parent_id] = sj._Join(parent_id, OrderedDict(), root_id=root_id)
        for k in kids:
            if k["id"] in join.children:
                continue
            # A report found on the record was made before supervision: how
            # that turn ended since is not taken up.
            join.children[k["id"]] = sj._Child(title=k["title"], reported=k["reported"],
                                               after="done" if k["reported"] else "")
            added += 1
            reported += 1 if k["reported"] else 0
    if merged and not added:
        return {"root": root_id, "adopted": False,
                "message": "That tree is already supervised, and it holds every child found. "
                           "Use action='retry' for nodes it gave up on."}
    _roots.setdefault(root_id, _Root(root_id))
    save(root_id)
    _log(root_id, "adopted", joins=len(plan), children=added, reported=reported, merged=merged)
    for old, new in takeovers:
        _log(root_id, "followed_handoff", node=old, to=new, via="adopt")
    ensure_loop()
    request_pass()
    return {"root": root_id, "adopted": True, "merged": merged, "joins": len(plan),
            "children": added, "reported": reported,
            "message": ((f"Added {added} conversation(s) to the supervised tree; "
                         if merged else
                         f"Supervising {added} conversation(s) under {len(plan)} parent(s); ")
                        + f"{reported} had already reported. The ones that have not are "
                        "restarted or reminded, and each parent is resumed when its "
                        "children have settled.")}


def status(conversation_id: Optional[str] = None, compact: bool = False) -> List[Dict[str, Any]]:
    """The supervised trees in this process (or the one holding
    ``conversation_id``), for a person or a model to read.  ``compact``
    gives one summary per tree: counts by state, the failed nodes, the
    outage if one is current.  A tree of fifty children is otherwise fifty
    entries with no total (reported 2026-12-01)."""
    from app.utils import spawn_join as sj
    active = set(sj._default_active())
    want = sj.root_of(conversation_id) if conversation_id else None
    out = []
    for root_id, root in _roots.items():
        if want and root_id != want:
            continue
        # As the passes left it; the window is the pass's to apply, on the
        # clock the passes run on.
        outage = ({"kind": root.outage_kind, "at": root.outage_at}
                  if root.outage_at is not None else None)
        if compact:
            counts: Dict[str, int] = {}
            joins_n = 0
            for join in sj._joins.values():
                if join.root_id != root_id:
                    continue
                joins_n += 1
                for s in sj.states(join, active).values():
                    counts[s] = counts.get(s, 0) + 1
            out.append({"root": root_id, "running": root_id in active, "resumed": root.resumed,
                        "lone": root.lone,
                        "retried": root.retried, "joins": joins_n, "children": counts,
                        "afterReport": len(root.aftercare),
                        "failed": list(root.failed), "outage": outage,
                        "log": str(_log_path(root_id))})
            continue
        joins = []
        for join in sj._joins.values():
            if join.root_id != root_id:
                continue
            joins.append({"parent": join.parent_id, "wakes": join.wakes, "children": [
                {"id": cid, "title": c.title, "state": sj.child_state(cid, c, active),
                 "pokes": c.pokes, "probes": c.probes, "lastCause": c.last_cause,
                 "reason": c.reason, "waitingOn": list(c.busy),
                 "reported": c.reported, "afterReport": c.after,
                 "halted": bool(c.halted), "paused": c.paused}
                for cid, c in join.children.items()]})
        out.append({"root": root_id, "running": root_id in active, "resumed": root.resumed,
                    "lone": root.lone, "halted": bool(root.halted),
                    "checked": root.checked, "retried": root.retried,
                    "failed": list(root.failed), "outage": outage, "joins": joins,
                    # Reported, parent resumed, still working or being restarted.
                    "afterReport": [
                        {"id": cid, "title": c.title, "running": cid in active,
                         "pokes": c.pokes, "probes": c.probes, "lastCause": c.last_cause}
                        for cid, c in root.aftercare.items()],
                    "log": str(_log_path(root_id))})
    return out
