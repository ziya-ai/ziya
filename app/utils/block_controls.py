"""
Per-block operator controls for a live task run.

An operator can act on ONE block of a running card -- and, through it, on
everything beneath that block -- while the rest of the run carries on:

``pause``   hold that subtree.  The executor stops before the block starts
            and at every boundary inside it (sequence siblings, loop
            iterations).  An in-flight Task finishes its current
            invocation first, exactly as with the run-level pause.  Lanes
            outside the subtree are unaffected.  Stays until cleared.
``skip``    one-shot.  Abandon the execution(s) of the block in flight
            when the request lands -- the in-flight Task is interrupted --
            or, when none is in flight, do not run its next execution.
            The block is recorded ``skipped`` and its sequence continues.
``bypass``  standing skip.  Every execution of the block is skipped,
            including the one in flight, until the control is cleared.
            Differs from ``skip`` only for a block inside a loop body.

Storage is a sidecar file in the run's own directory
(``task_runs/<run_id>/block_controls.json``) rather than a field on the
run record, for two reasons.  The run record is rewritten by the executor
with an unguarded read-modify-write on every block transition and
heartbeat, so an endpoint write to it can be lost underneath a concurrent
executor write (and vice versa).  And the executor must poll for a skip
while a Task is in flight: stat-ing a small file is free, whereas the run
record is large, encrypted at rest, and re-parsed on every read.

The file holds block ids and action names only.  Writers serialize on an
exclusive lock (``block_controls.lock``) and replace the file atomically.
"""

import json
import os
import time
from pathlib import Path
from typing import Any, Dict, Optional, Sequence, Tuple

from ..storage.base import contained_path
from .file_locking import lock_exclusive, unlock
from .run_time import now_ms

ACTIONS = ("pause", "skip", "bypass")

# Summary of the artifact that stands in for an operator-skipped block.
# Shared so readers can recognise the marker without string-guessing.
OPERATOR_SKIP_SUMMARY = "(skipped by operator)"

# (block_id, frame_started_ms), outermost first: the blocks the executor
# is currently inside, each with when that execution of it began.
BlockPath = Tuple[Tuple[str, int], ...]

# Readers of one controls file share a stat for this long.  Every lane with
# a Task in flight polls its reader on the event loop, and each stat gives
# up the GIL: of 49 stall reports of 2026-12-23 the loop was in
# ``ControlReader.get`` in six.  A write from this process forgets the
# shared stat, so only a control set by another process waits (at most
# this long, on top of the poll) to be seen.
STAT_SHARE_SECS = 0.4
# controls path -> (monotonic, (mtime_ns, size) or None when absent)
_stat_seen: Dict[str, Tuple[float, Optional[Tuple[int, int]]]] = {}


def controls_path(runs_dir: Path, run_id: str) -> Path:
    return contained_path(Path(runs_dir), run_id) / "block_controls.json"


def _lock_path(runs_dir: Path, run_id: str) -> Path:
    return contained_path(Path(runs_dir), run_id) / "block_controls.lock"


def _load(path: Path) -> Dict[str, Dict[str, Any]]:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    if not isinstance(data, dict):
        return {}
    return {
        str(k): v for k, v in data.items()
        if isinstance(v, dict) and v.get("action") in ACTIONS
    }


def read_controls(runs_dir: Path, run_id: str) -> Dict[str, Dict[str, Any]]:
    """Every control currently set on ``run_id``, keyed by block id."""
    return _load(controls_path(runs_dir, run_id))


def _mutate(runs_dir: Path, run_id: str, fn) -> Dict[str, Dict[str, Any]]:
    """Locked read-modify-write.  ``fn`` edits the dict in place and
    returns True when it changed something."""
    path = controls_path(runs_dir, run_id)
    path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(str(_lock_path(runs_dir, run_id)), os.O_RDWR | os.O_CREAT, 0o600)
    try:
        lock_exclusive(fd)
        try:
            controls = _load(path)
            if fn(controls):
                tmp = path.with_suffix(f".tmp.{os.getpid()}")
                tmp.write_text(json.dumps(controls), encoding="utf-8")
                os.replace(str(tmp), str(path))
                _stat_seen.pop(str(path), None)
            return controls
        finally:
            unlock(fd)
    finally:
        os.close(fd)


def set_control(
    runs_dir: Path, run_id: str, block_id: str, action: str,
) -> Dict[str, Dict[str, Any]]:
    """Set (or replace) the control on ``block_id``.  Returns all controls."""
    if action not in ACTIONS:
        raise ValueError(f"unknown block control {action!r}")

    def _apply(controls: Dict[str, Dict[str, Any]]) -> bool:
        controls[block_id] = {
            "action": action, "requested_at": now_ms(), "holding": False,
        }
        return True
    return _mutate(runs_dir, run_id, _apply)


def clear_control(
    runs_dir: Path, run_id: str, block_id: str,
    only_requested_at: Optional[int] = None,
) -> Dict[str, Dict[str, Any]]:
    """Remove the control on ``block_id``.

    ``only_requested_at`` makes the removal conditional on the entry still
    being the one the caller saw, so the executor consuming a one-shot
    skip cannot delete a newer request that replaced it meanwhile.
    """
    def _apply(controls: Dict[str, Dict[str, Any]]) -> bool:
        cur = controls.get(block_id)
        if cur is None:
            return False
        if (only_requested_at is not None
                and cur.get("requested_at") != only_requested_at):
            return False
        del controls[block_id]
        return True
    return _mutate(runs_dir, run_id, _apply)


def mark_holding(
    runs_dir: Path, run_id: str, block_id: str, holding: bool,
) -> None:
    """Record whether the executor is actually stopped at a pause.

    Distinguishes "pause requested, a Task is still finishing" from
    "held", across reloads.  No-op when the control is gone.
    """
    def _apply(controls: Dict[str, Dict[str, Any]]) -> bool:
        cur = controls.get(block_id)
        if cur is None or cur.get("action") != "pause":
            return False
        if bool(cur.get("holding")) == holding:
            return False
        cur["holding"] = holding
        return True
    _mutate(runs_dir, run_id, _apply)


class ControlReader:
    """Cached reads for the executor's poll loop.

    Re-parses only when the file's (mtime, size) moved, and the stat is
    shared between every reader of the file (``STAT_SHARE_SECS``), so
    polling a run costs a few stats a second however many lanes poll.
    """

    def __init__(self, runs_dir: Path, run_id: str) -> None:
        self.runs_dir = Path(runs_dir)
        self.run_id = run_id
        self._path = controls_path(self.runs_dir, run_id)
        self._key = str(self._path)
        self._stamp: Optional[Tuple[int, int]] = None
        self._cached: Dict[str, Dict[str, Any]] = {}

    def invalidate(self) -> None:
        self._stamp = None
        _stat_seen.pop(self._key, None)

    def _stat(self) -> Optional[Tuple[int, int]]:
        now = time.monotonic()
        seen = _stat_seen.get(self._key)
        if seen is not None and now - seen[0] < STAT_SHARE_SECS:
            return seen[1]
        try:
            st = os.stat(self._path)
            stamp: Optional[Tuple[int, int]] = (st.st_mtime_ns, st.st_size)
        except OSError:
            stamp = None
        if len(_stat_seen) > 1024:
            _stat_seen.clear()
        _stat_seen[self._key] = (now, stamp)
        return stamp

    def get(self) -> Dict[str, Dict[str, Any]]:
        stamp = self._stat()
        if stamp is None:
            self._stamp = None
            self._cached = {}
            return self._cached
        if stamp != self._stamp:
            self._cached = _load(self._path)
            self._stamp = stamp
        return self._cached


def pause_target(
    controls: Dict[str, Dict[str, Any]], path: Sequence[Tuple[str, int]],
) -> Optional[str]:
    """Outermost block on ``path`` carrying a pause, or None."""
    for block_id, _started in path:
        cur = controls.get(block_id)
        if cur and cur.get("action") == "pause":
            return block_id
    return None


def ingest_skips(
    controls: Dict[str, Dict[str, Any]], path: Sequence[Tuple[str, int]],
    memo: Dict[str, Dict[str, Any]], inflight: Dict[str, int],
) -> Dict[str, int]:
    """Move one-shot skips on ``path`` from the file into ``memo``.

    A one-shot skip is consumed the first time the executor sees it, and
    from then on lives in the executor's memory: several concurrent
    executions of one block (a parallel loop's lanes) must all reach the
    same verdict, which a file entry removed by the first of them could
    not give the rest.  ``pending_next`` records that nothing was in
    flight at that moment, so the skip belongs to the next execution to
    start instead.

    Returns ``{block_id: requested_at}`` for the entries taken, which the
    caller removes from the file.
    """
    taken: Dict[str, int] = {}
    for block_id, _started in path:
        cur = controls.get(block_id)
        if not cur or cur.get("action") != "skip":
            continue
        requested_at = int(cur.get("requested_at") or 0)
        prior = memo.get(block_id)
        if prior and prior.get("requested_at") == requested_at:
            continue
        memo[block_id] = {
            "requested_at": requested_at,
            "pending_next": inflight.get(block_id, 0) == 0,
        }
        taken[block_id] = requested_at
    return taken


def skip_target(
    controls: Dict[str, Dict[str, Any]], path: Sequence[Tuple[str, int]],
    memo: Dict[str, Dict[str, Any]], entering: bool,
) -> Optional[str]:
    """Outermost block on ``path`` whose current execution is to be skipped.

    ``entering`` says the last frame of ``path`` has not started yet, which
    is the only frame that may take a ``pending_next`` skip.
    """
    last = len(path) - 1
    for i, (block_id, started) in enumerate(path):
        cur = controls.get(block_id)
        if cur and cur.get("action") == "bypass":
            return block_id
        m = memo.get(block_id)
        if not m:
            continue
        if started <= m["requested_at"]:
            return block_id
        if entering and i == last and m.get("pending_next"):
            m["pending_next"] = False
            return block_id
    return None
