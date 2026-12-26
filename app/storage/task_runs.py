"""
Task run storage — file-per-run under a project directory.

Follows the same pattern as TaskCardStorage.  Runs are ephemeral
but persist enough for the frontend to poll status and read final
artifacts across reloads.
"""

import functools
import json
import os
import threading
import time
import uuid
import logging
from pathlib import Path
from typing import Optional, List, Dict, Any

from .base import BaseStorage, contained_path
from ..models.task_run import (
    TaskRun, TaskRunCreate, TaskRunBlockState, IterationSummary, ProgressNote,
    TERMINAL_RUN_STATUSES,
)
from ..utils.file_locking import lock_exclusive

# Cap on the retained progress trail.  Bounded because a long campaign
# emits a note per tool call: the trail is a readable narrative, not an
# audit log, and an unbounded list would grow the run file (rewritten in
# full on every heartbeat) without bound.  Oldest entries are evicted.
PROGRESS_NOTE_CAP = 200
from ..models.task_card import Artifact
from ..utils.run_time import normalize_artifact, normalize_run_record, now_ms

logger = logging.getLogger(__name__)

# Throttle for _touch_source_conversation: at most one conversation
# recency bump per chat per interval.  Module-level (like the chats
# summary cache) because TaskRunStorage is constructed per-request on
# the API paths, so an instance map would never see its own history.
CHAT_TOUCH_INTERVAL_S = 30.0
# The same for the 5-second heartbeat (record_activity).  A touch reads,
# decrypts, parses and rewrites the conversation's whole record (up to
# 24 MB) to move one field; every 30 s per running run, it was one of the
# heartbeat thread's two places in the full-collection reports of the
# stall log of 2026-12-25.  Status changes keep the shorter interval.
HEARTBEAT_TOUCH_INTERVAL_S = 300.0
_chat_touch_times: Dict[str, float] = {}

# One re-entrant lock per run file, shared by every TaskRunStorage instance
# in the process.  Every mutator reads the whole record, changes a field and
# rewrites the file, so two of them at once lose one change: the executor
# writes from the event loop while the pause / resume / step / ask endpoints
# (plain ``def`` handlers) write from worker threads, and a pause landing
# inside a ~50 ms rewrite of a 7 MB record was silently undone.  Shared at
# module level because the API builds a new instance per request.
# Re-entrant because mutators call each other (mark_aborted -> mark_held).
# In-process only: a sibling server sharing ~/.ziya is not serialised here.
_run_locks: Dict[str, threading.RLock] = {}
_run_locks_guard = threading.Lock()


def _lock_for(path: str) -> threading.RLock:
    with _run_locks_guard:
        lock = _run_locks.get(path)
        if lock is None:
            lock = _run_locks[path] = threading.RLock()
        return lock


def _mutates_run(method):
    """Hold the run's lock for the whole read-modify-write of ``method``.

    For methods whose first argument is ``run_id``.  Every method that
    rewrites an existing run file carries this; the test
    ``test_every_run_mutator_holds_the_run_lock`` keeps that true.
    """
    @functools.wraps(method)
    def wrapper(self, run_id, *args, **kwargs):
        with self.run_lock(run_id):
            return method(self, run_id, *args, **kwargs)
    return wrapper


class TaskRunStorage(BaseStorage[TaskRun]):
    """CRUD for TaskRuns scoped to a project."""

    def __init__(self, project_dir: Path):
        self.runs_dir = project_dir / "task_runs"
        super().__init__(self.runs_dir)
        # Process-local registry of run_ids whose ``_run`` coroutine is
        # currently executing in this server.  Server restarts wipe the
        # set; the on-disk ``status`` is the durable record.  Used by
        # the cancel endpoint to distinguish between "live executor —
        # set the flag, the loop will honor it" and "zombie run from a
        # prior server lifetime — force-cancel directly".
        self._active_runs: set[str] = set()
        # Open fds of the per-run advisory locks THIS instance holds
        # (see mark_active).  The lock, not the set above, is what a
        # sibling server process consults before reconciling a run.
        self._run_locks: Dict[str, int] = {}
        # Runs we have already warned about being terminal on disk while
        # their executor is still live here (status flipped externally).
        self._desync_warned: set[str] = set()
        # Per-run wall-clock of the last heartbeat WRITE, for the
        # record_activity throttle.  Process-local by design.
        self._last_activity_write: Dict[str, float] = {}

    def _run_file(self, run_id: str) -> Path:
        return contained_path(self.runs_dir, f"{run_id}.json")

    def run_lock(self, run_id: str) -> threading.RLock:
        """The in-process lock serialising writes to one run's record.

        Hold it around any read-modify-write of the run file done outside
        this class (the cancel endpoint's force path, the consent ledger's
        scope stamp), so it cannot interleave with the mutators below.
        """
        return _lock_for(str(self._run_file(run_id)))

    def _iteration_dir(self, run_id: str) -> Path:
        return contained_path(self.runs_dir, run_id) / "iterations"

    def journal_path(self, run_id: str) -> Path:
        """On-disk live-event journal for ``run_id``, written by the
        executing process and tailed by sibling servers (see
        app/agents/task_run_stream_relay.py).  Removed with the run."""
        return contained_path(self.runs_dir, run_id) / "events.jsonl"

    def _iteration_file(
        self, run_id: str, block_id: str, index: int,
        pass_key: Optional[str] = None,
    ) -> Path:
        # A nested loop's pass is part of the artifact's identity; without
        # it each outer pass overwrote the previous pass's files.  The
        # top-level name is unchanged so existing runs stay readable.
        if pass_key:
            return self._iteration_dir(run_id) / f"{block_id}_p{pass_key}_{index}.json"
        return self._iteration_dir(run_id) / f"{block_id}_{index}.json"

    def _touch_source_conversation(self, run: Any,
                                   interval: float = CHAT_TOUCH_INTERVAL_S) -> None:
        """Bump the source conversation's ``lastActiveAt`` so a chat
        with a bound task card sorts to the top of the conversation
        list the same way a new message would.

        Best-effort and silent: the run record is the durable source
        of truth, and the conversation bump is a UI convenience that
        must never break an actual run write.  A run with no
        ``source_conversation_id`` (headless/scheduled launches) is a
        normal no-op.  Throttled per chat because record_activity
        heartbeats arrive every few seconds and the touch rewrites the
        whole chat file, which can be large.  ``run`` is a TaskRun or a
        raw run record (record_activity).
        """
        if isinstance(run, dict):
            chat_id = run.get("source_conversation_id")
        else:
            chat_id = getattr(run, "source_conversation_id", None) if run else None
        if not chat_id:
            return
        now = time.time()
        if now - _chat_touch_times.get(chat_id, 0.0) < interval:
            return
        try:
            from .chats import ChatStorage
            ChatStorage(self.runs_dir.parent).touch(chat_id)
            _chat_touch_times[chat_id] = now
        except Exception:  # noqa: BLE001 — a UI convenience, never fatal
            pass

    def get(self, run_id: str) -> Optional[TaskRun]:
        data = self._read_json(self._run_file(run_id))
        if data:
            # Records written before 2026-09 carry executor-side timestamps
            # in seconds; upgrade to ms in memory.  Lazy on purpose — see
            # app/utils/run_time.py for why there is no mass rewrite.
            return TaskRun(**normalize_run_record(data))
        return None

    # path -> (mtime_ns, size, inode, cancel_requested, pause_requested,
    # checked_at).  Shared by every instance (keys are absolute paths).
    # The stamp is None in an entry noted from a write by this process.
    _flag_cache: Dict[str, tuple] = {}
    # A check within this long of the last look is answered from the cache
    # with no file call.
    FLAG_RECHECK_SECS = 0.5

    def _write_json(self, filepath: Path, data: dict) -> None:
        super()._write_json(filepath, data)
        # The flags just written are known without reading them back, so a
        # request made in this process is seen at the next check.  The
        # entry carries the stamp of the file just written: with no stamp,
        # the first check after FLAG_RECHECK_SECS saw a "changed" file and
        # parsed the whole record on the event loop after every heartbeat.
        if isinstance(data, dict) and "cancel_requested" in data:
            try:
                st = Path(filepath).stat()
            except OSError:
                # Not on disk as written: keep nothing, the next check reads.
                self._flag_cache.pop(str(filepath), None)
                return
            self._note_flags(str(filepath), (st.st_mtime_ns, st.st_size, st.st_ino), data)

    def _note_flags(self, key: str, stamp: tuple, data: dict) -> tuple:
        flags = (bool(data.get("cancel_requested")), bool(data.get("pause_requested")))
        if len(self._flag_cache) > 4096:
            self._flag_cache.clear()
        self._flag_cache[key] = stamp + flags + (time.monotonic(),)
        return flags

    def control_flags(self, run_id: str) -> tuple:
        """``(cancel_requested, pause_requested)`` of a run.

        The executor asks at every block boundary, on the event loop.
        ``get()`` parses and validates the whole record for that (22 ms for
        a 7 MB record, several times per boundary); the loop was caught in
        it while three other threads wanted the GIL (stall report of
        2026-12-07).  Here the flags come from the raw record and are kept
        against the file's stamp.  Every writer replaces the file by
        rename, so a request from any instance or process changes the
        stamp; while it is unchanged a check is one stat.

        Each file call gives up the GIL, and the loop then waits its turn
        to get it back: of 49 stall reports of 2026-12-23 the loop was in
        this stat in three and in the re-read in one.  Checks within
        ``FLAG_RECHECK_SECS`` of the last look share it, and a write from
        this process records its own flags, so only a request written by
        another process waits (at most that long) to be seen.
        """
        path = self._run_file(run_id)
        key = str(path)
        hit = self._flag_cache.get(key)
        now = time.monotonic()
        if hit is not None and now - hit[5] < self.FLAG_RECHECK_SECS:
            return hit[3:5]
        try:
            st = path.stat()
        except OSError:
            return (False, False)
        stamp = (st.st_mtime_ns, st.st_size, st.st_ino)
        if hit is not None and hit[:3] == stamp:
            self._flag_cache[key] = hit[:5] + (now,)
            return hit[3:5]
        data = self._read_json(path)
        if not data:
            return (False, False)       # unreadable now; not kept, tried again
        return self._note_flags(key, stamp, data)

    def read_run_file(self, path: str) -> Optional[Dict[str, Any]]:
        """Read ONE run record by path, as a raw dict.

        The per-file reader ``RunStatusIndexCache.get`` injects.  Returns the
        decoded dict rather than a ``TaskRun`` on purpose: the cache needs
        four scalar fields (``summarize_run`` accepts a dict), and building
        the full model would pay validation over block states, iteration
        summaries and artifacts for every changed run on every poll — the
        cost the status index exists to avoid.

        Both sides of the containment check are resolved, so a project
        directory reached through a symlink still reads.  Comparing an
        unresolved scanned path against a resolved base would refuse every
        file in that case and hand back an empty index — the same
        silent-empty failure this reader was added to fix.

        Returns None for a missing, empty, corrupt or undecryptable file, so
        one bad record cannot break the whole index.
        """
        try:
            resolved = Path(path).resolve()
            base = self.runs_dir.resolve()
        except OSError as e:
            logger.warning("read_run_file could not resolve %s: %s", path, e)
            return None
        try:
            resolved.relative_to(base)
        except ValueError:
            logger.warning("read_run_file refused out-of-tree path: %s", path)
            return None
        return self._read_json(resolved)

    def list(self, card_id: Optional[str] = None) -> List[TaskRun]:
        runs: List[TaskRun] = []
        if self.runs_dir.exists():
            for run_file in self.runs_dir.glob("*.json"):
                data = self._read_json(run_file)
                if data:
                    try:
                        run = TaskRun(**normalize_run_record(data))
                    except (ValueError, TypeError) as e:
                        logger.warning(f"Skipping corrupt task run {run_file}: {e}")
                        continue
                    if card_id and run.card_id != card_id:
                        continue
                    runs.append(run)
        return sorted(runs, key=lambda r: r.created_at, reverse=True)

    # path -> (mtime_ns, size, inode, head) of a run record, where head is
    # its top-level scalar fields.  Shared by every instance (keys are
    # absolute paths).
    _summary_cache: Dict[str, tuple] = {}

    def list_heads(self, card_id: Optional[str] = None) -> List[Dict[str, Any]]:
        """Each run's top-level scalar fields (ids, status, times, attempt),
        newest first, optionally of one card.  No block states, iteration
        summaries, artifacts or snapshots.

        For listings.  ``list()`` returns whole records: 55 MB of JSON for
        one project's 178 runs, which the deck asked for on every open and
        every 4 s while a run was live.  A file is read again only when it
        changes.
        """
        out: List[Dict[str, Any]] = []
        if not self.runs_dir.exists():
            return out
        prefix = str(self.runs_dir) + os.sep
        seen = set()
        for run_file in self.runs_dir.glob("*.json"):
            key = str(run_file)
            try:
                st = run_file.stat()
            except OSError:
                continue
            seen.add(key)
            stamp = (st.st_mtime_ns, st.st_size, st.st_ino)
            cached = self._summary_cache.get(key)
            if cached is None or cached[:3] != stamp:
                data = self._read_json(run_file)
                if not isinstance(data, dict) or not data:
                    continue        # unreadable now; not cached, tried again
                head = normalize_run_record({
                    k: v for k, v in data.items()
                    if v is None or isinstance(v, (str, int, float, bool))
                })
                cached = stamp + (head,)
                self._summary_cache[key] = cached
            head = cached[3]
            if not head.get("card_id") or (card_id and head["card_id"] != card_id):
                continue
            out.append(dict(head))
        # Records deleted since the last call.
        for key in [k for k in list(self._summary_cache)
                    if k.startswith(prefix) and k not in seen]:
            self._summary_cache.pop(key, None)
        return sorted(out, key=lambda h: h.get("created_at") or 0, reverse=True)

    # path -> (mtime_ns, size, inode, card_id, status) of a run record.  A
    # finished run is read once per process; a file is read again only
    # when it changes.  Shared by every instance (keys are absolute paths).
    _head_cache: Dict[str, tuple] = {}

    def live_runs(self, card_id: Optional[str] = None) -> List[TaskRun]:
        """Runs whose status is live (LIVE_RUN_STATUSES), newest first,
        optionally of one card.

        ``list()`` decrypts, parses and validates every run of the project
        to answer this.  The scheduler's concurrency gate asked it on every
        tick a slot was due, on the event loop: the loop was caught inside
        it parsing a project's 527 MB of run history (stall report of
        2026-12-06).  Here only changed files are read and only matching
        runs are built.
        """
        from ..models.task_run import LIVE_RUN_STATUSES
        out: List[TaskRun] = []
        if not self.runs_dir.exists():
            return out
        for run_file in self.runs_dir.glob("*.json"):
            key = str(run_file)
            try:
                st = run_file.stat()
            except OSError:
                continue
            stamp = (st.st_mtime_ns, st.st_size, st.st_ino)
            head = self._head_cache.get(key)
            data = None
            if head is None or head[:3] != stamp:
                data = self._read_json(run_file)
                if not data:
                    continue        # unreadable now; not cached, tried again
                head = stamp + (data.get("card_id"), data.get("status"))
                self._head_cache[key] = head
            if head[4] not in LIVE_RUN_STATUSES or (card_id and head[3] != card_id):
                continue
            if data is None:
                data = self._read_json(run_file)
                if not data:
                    continue
            try:
                run = TaskRun(**normalize_run_record(data))
            except (ValueError, TypeError) as e:
                logger.warning(f"Skipping corrupt task run {run_file}: {e}")
                continue
            if run.status in LIVE_RUN_STATUSES and (not card_id or run.card_id == card_id):
                out.append(run)
        return sorted(out, key=lambda r: r.created_at or 0, reverse=True)

    def create(self, data: TaskRunCreate) -> TaskRun:
        run_id = str(uuid.uuid4())
        now = now_ms()
        run = TaskRun(
            id=run_id,
            card_id=data.card_id,
            source_conversation_id=data.source_conversation_id,
            # Named explicitly for the same reason the fields below are:
            # this constructor lists fields one by one rather than
            # splatting ``data``, so an unnamed field is silently dropped
            # and every run would fall back to the "interactive" default.
            launch_context=data.launch_context,
            # Copied through explicitly: this constructor lists fields
            # one by one rather than splatting ``data``, so a new
            # TaskRunCreate field is silently dropped unless named here.
            # Needed by resume, which reconstructs ExecutionContext from
            # the run record alone.
            parameter_overrides=dict(data.parameter_overrides or {}),
            # Lineage.  root_run_id defaults to SELF so an initial run is
            # the root of its own lineage and the whole chain is always
            # one ``root_run_id`` filter — no parent-pointer walk, and no
            # null-root special case in the UI.
            root_run_id=data.root_run_id or run_id,
            parent_run_id=data.parent_run_id,
            attempt=max(1, data.attempt),
            resume_kind=data.resume_kind or "initial",
            resumed_from_block_id=data.resumed_from_block_id,
            # Mid-loop resume position.  Must be named explicitly for the
            # same reason parameter_overrides is: this constructor does not
            # splat ``data``, so an unnamed field is silently dropped and
            # the resume would quietly restart the loop at 0.
            resume_from_iteration=data.resume_from_iteration,
            resume_iteration_artifacts=dict(data.resume_iteration_artifacts or {}),
            status="queued",
            created_at=now,
            updated_at=now,
        )
        self._write_json(self._run_file(run_id), run.model_dump())
        self._touch_source_conversation(run)
        return run

    def lineage_root(self, run_id: str) -> Optional[str]:
        """The lineage a run belongs to, read from its head; None when there
        is no such run."""
        for head in self.list_heads():
            if head.get("id") == run_id:
                return head.get("root_run_id") or run_id
        return None

    @staticmethod
    def _without_bodies(run: TaskRun) -> TaskRun:
        """``run`` with block statuses and iteration summaries kept and
        everything large dropped: artifacts, snapshots, the progress trail."""
        states = {
            bid: st.model_copy(update={"artifact": None})
            for bid, st in (run.block_states or {}).items()
        }
        return run.model_copy(update={
            "artifact": None, "block_states": states,
            "resume_iteration_artifacts": {}, "progress_notes": [],
            "card_snapshot": None, "call_snapshots": {},
            "permissions_snapshot": None,
        })

    def list_lineage(self, root_run_id: str, light: bool = False) -> List[TaskRun]:
        """Every attempt sharing a lineage, oldest attempt first.

        Drives the tile's attempt rail.  Sorted by ``attempt`` rather
        than ``created_at`` so the displayed ordinals are monotonic even
        if two attempts land in the same millisecond.  Falls back to
        matching the id itself, so a run written before lineage tracking
        (``root_run_id`` absent) still returns itself rather than nothing.

        The members are found from the run heads and only their records
        are read.  This used ``list()``, which parses every run of the
        project: 2.3 s for a two-attempt lineage in a project with 365
        runs.  ``light`` drops the artifacts and snapshots, which the rail
        does not show (9.4 MB for those two attempts).
        """
        out: List[TaskRun] = []
        for head in self.list_heads():
            rid = head.get("id")
            if not rid or (head.get("root_run_id") or rid) != root_run_id:
                continue
            try:
                run = self.get(rid)
            except (ValueError, TypeError) as e:
                logger.warning(f"Skipping corrupt task run {rid}: {e}")
                continue
            if run is not None:
                out.append(self._without_bodies(run) if light else run)
        return sorted(out, key=lambda r: (r.attempt or 1, r.created_at))

    def record_etag(self, run_id: str) -> Optional[str]:
        """A validator for the current content of a run record; None when
        there is no record.  Every writer replaces the file by rename, so
        the stamp changes with every write."""
        try:
            st = self._run_file(run_id).stat()
        except OSError:
            return None
        return f'"{st.st_mtime_ns:x}-{st.st_size:x}-{st.st_ino:x}"'

    @_mutates_run
    def update_status(
        self, run_id: str, status: str,
        error: Optional[str] = None,
    ) -> Optional[TaskRun]:
        run = self.get(run_id)
        if not run:
            return None
        run.status = status  # type: ignore[assignment]
        if status == "running" and run.started_at is None:
            run.started_at = now_ms()
        # Terminal statuses stamp completed_at, which drives the tile's
        # runtime display and stops record_activity from letting
        # heartbeats through.  Uses the shared set rather than an inline
        # tuple: this list happened to be the CORRECT one while four
        # endpoint guards disagreed with it, and two lists that must
        # agree are what let that drift go unnoticed.
        if status in TERMINAL_RUN_STATUSES:
            run.completed_at = now_ms()
        if error:
            run.error = error
        run.updated_at = now_ms()
        self._write_json(self._run_file(run_id), run.model_dump())
        # The sidebar's project-wide status index memoises on the run
        # DIRECTORY's mtime, and rewriting a file's contents does not
        # reliably bump that — so a run going running -> held would leave
        # every conversation row stale until some unrelated write happened
        # to create or delete a file.  Cheap: the index is process-local
        # and this only drops a dict reference.
        try:
            from ..utils.run_status_index import invalidate_for
            invalidate_for(str(self.runs_dir))
        except Exception:  # noqa: BLE001 — an indicator must never break a write
            pass
        self._touch_source_conversation(run)
        return run

    @_mutates_run
    def record_activity(
        self, run_id: str, note: Optional[str] = None,
        min_interval_s: float = 5.0,
        source: Optional[str] = None,
    ) -> Optional[Dict[str, Any]]:
        """Heartbeat: stamp ``last_activity_at`` (+ optional
        ``progress_note``) on the run file.

        Throttled to one disk write per ``min_interval_s`` per run so
        per-token text deltas don't become a write storm.  A call
        carrying a genuinely NEW note bypasses the throttle so the
        surfaced note is never stale relative to the last tool call.
        No-op for unknown or already-terminal runs.

        A note is ALSO appended to ``progress_notes``, the bounded trail
        that survives being overwritten.  ``source`` (``"model"`` for a
        ``<progress note=.../>`` tag, else None for a tool-derived line)
        is carried through so the UI can prefer the richer kind without
        discarding the other.

        Works on the raw record and returns it (None when nothing was
        written).  Building the TaskRun model of a multi-megabyte record
        and dumping it back, every 5 s per running run, was the heartbeat
        thread's place in the full-collection reports of the stall log of
        2026-12-25.  The record is one a model_dump wrote, and the fields
        changed here have the model's shape.
        """
        now = time.time()
        last = self._last_activity_write.get(run_id, 0.0)
        # Cheap path: throttled, note-less heartbeat — skip the disk
        # read entirely.
        if note is None and (now - last) < min_interval_s:
            return None
        run = self._read_json(self._run_file(run_id))
        if not isinstance(run, dict) or not run:
            return None
        normalize_run_record(run)
        status = run.get("status")
        if status not in ("queued", "running"):
            # Never resurrect activity on a terminal run.  If THIS process
            # still has a live executor for it, something else flipped the
            # status underneath us; say so once rather than going blind.
            if run_id in self._active_runs and run_id not in self._desync_warned:
                self._desync_warned.add(run_id)
                logger.warning(
                    f"Run {run_id[:8]} is '{status}' on disk but its "
                    f"executor is live in this process; heartbeats dropped"
                )
            return None
        if note is not None and note == run.get("progress_note") \
                and (now - last) < min_interval_s:
            return None
        run["last_activity_at"] = int(now * 1000)
        if note is not None:
            run["progress_note"] = note
            # Append to the durable trail, skipping an exact consecutive
            # repeat: a loop running the same command every iteration would
            # otherwise fill the whole window with one line and evict the
            # phase notes that give the trail its value.
            notes = run.get("progress_notes")
            if not isinstance(notes, list):
                notes = []
            if not notes or not isinstance(notes[-1], dict) or notes[-1].get("note") != note:
                notes.append({"note": note, "at": int(now * 1000), "source": source})
                if len(notes) > PROGRESS_NOTE_CAP:
                    del notes[:-PROGRESS_NOTE_CAP]
            run["progress_notes"] = notes
        run["updated_at"] = int(now * 1000)
        self._write_json(self._run_file(run_id), run)
        self._last_activity_write[run_id] = now
        self._touch_source_conversation(run, interval=HEARTBEAT_TOUCH_INTERVAL_S)
        return run

    @_mutates_run
    def set_artifact(
        self, run_id: str, artifact: Artifact,
    ) -> Optional[TaskRun]:
        run = self.get(run_id)
        if not run:
            return None
        run.artifact = artifact
        run.updated_at = now_ms()
        self._write_json(self._run_file(run_id), run.model_dump())
        return run

    @_mutates_run
    def set_block_state(
        self, run_id: str, state: TaskRunBlockState,
    ) -> Optional[TaskRun]:
        run = self.get(run_id)
        if not run:
            return None
        run.block_states[state.block_id] = state
        run.updated_at = now_ms()
        self._write_json(self._run_file(run_id), run.model_dump())
        return run

    @_mutates_run
    def update_block_status(
        self, run_id: str, block_id: str, status: str,
        error: Optional[str] = None,
        artifact: Optional[Artifact] = None,
    ) -> None:
        """Update one block's lifecycle status in place, preserving its
        iteration_summaries (unlike set_block_state, which replaces the
        whole state object).  Called by the block executor as each
        structural block starts/finishes so the REST snapshot can drive
        the run map after reload/reconnect.

        Timestamps: started_at is set on the first transition to
        "running"; completed_at on any terminal status (done / failed /
        cancelled / skipped).
        """
        run = self.get(run_id)
        if not run:
            return
        state = run.block_states.get(block_id)
        if state is None:
            return
        state.status = status  # type: ignore[assignment]
        now = now_ms()
        if status == "running" and state.started_at is None:
            state.started_at = now
        elif status in ("done", "failed", "cancelled", "skipped", "held"):
            state.completed_at = now
        if error:
            state.error = error[:500]
        # Persist the block's own artifact on the terminal write so its
        # output survives reload.  Loop *iterations* already persist via
        # write_iteration_artifact; this covers structural blocks
        # (planner, verifier, the loop container's summary) which
        # otherwise left only status behind.
        if artifact is not None:
            state.artifact = artifact
        run.block_states[block_id] = state
        run.updated_at = int(time.time() * 1000)
        self._write_json(self._run_file(run_id), run.model_dump())

    @_mutates_run
    def set_block_planned_iterations(
        self, run_id: str, block_id: str, planned: int,
    ) -> None:
        """Record a loop's planned iteration total, in place.

        Written by the executor when a Repeat(for_each) resolves its
        roster, so the run map can render loop progress as "n/m".  The
        roster exists only at run time — the card itself cannot answer
        "m" — and without a persisted record the denominator would
        vanish on reload and be unknowable for a partial run.  Silently
        a no-op when the block was never seeded, matching
        update_block_status.
        """
        run = self.get(run_id)
        if not run:
            return
        state = run.block_states.get(block_id)
        if state is None:
            return
        state.planned_iterations = planned
        run.block_states[block_id] = state
        run.updated_at = now_ms()
        self._write_json(self._run_file(run_id), run.model_dump())

    @_mutates_run
    def set_permissions_snapshot(
        self, run_id: str, snapshot: dict,
    ) -> Optional[TaskRun]:
        """Record the effective permissions captured at launch time.

        The snapshot is opaque to storage — its schema is defined in
        ``app/utils/permissions_snapshot.py``.  Only set once per run,
        immediately after creation; later updates would defeat the
        audit-trail purpose."""
        run = self.get(run_id)
        if not run:
            return None
        run.permissions_snapshot = snapshot
        run.updated_at = now_ms()
        self._write_json(self._run_file(run_id), run.model_dump())
        return run

    @_mutates_run
    def set_card_snapshot(
        self, run_id: str, snapshot: dict,
    ) -> Optional[TaskRun]:
        """Record the card definition (name/description/root) captured at
        launch.  Set once per run, immediately after creation, so later
        edits to the card don't rewrite what this run is shown to have
        executed."""
        run = self.get(run_id)
        if not run:
            return None
        run.card_snapshot = snapshot
        run.updated_at = now_ms()
        self._write_json(self._run_file(run_id), run.model_dump())
        return run

    @_mutates_run
    def record_call(
        self, run_id: str, block_id: str,
        call_snapshot: dict,
        block_scopes: Optional[dict] = None,
    ) -> Optional[TaskRun]:
        """Record a resolved Call target and its callee's block scopes.

        Both halves land in one read-merge-write because they are written
        at the same instant and a Call inside a loop body would otherwise
        cost two disk round-trips per iteration.

        Additive only: an existing ``call_snapshots`` entry or
        ``block_scopes`` key is never overwritten.  That is what preserves
        the audit-trail guarantee those records carry — appending a callee
        the run actually invoked is recording history, whereas replacing
        an existing entry would rewrite it.  It also makes a repeated call
        (same block, later loop iteration) naturally idempotent, and the
        no-op case skips the write entirely rather than rewriting the run
        file once per iteration.
        """
        run = self.get(run_id)
        if not run:
            return None
        dirty = False
        if block_id and block_id not in (run.call_snapshots or {}):
            run.call_snapshots[block_id] = call_snapshot
            dirty = True
        if block_scopes:
            # permissions_snapshot may be absent when its launch-time
            # capture failed (non-fatal by design).  Seed a minimal shell
            # rather than dropping the callee's scopes on the floor: a
            # partial audit trail beats a silently empty one.
            snap = run.permissions_snapshot
            if snap is None:
                snap = {"block_scopes": {}}
                run.permissions_snapshot = snap
            existing = snap.setdefault("block_scopes", {})
            for key, value in block_scopes.items():
                if key not in existing:
                    existing[key] = value
                    dirty = True
        if not dirty:
            return run
        run.updated_at = now_ms()
        self._write_json(self._run_file(run_id), run.model_dump())
        return run

    def update(self, run_id: str, data) -> Optional[TaskRun]:
        """BaseStorage contract.  Task runs don't have a generic update
        path — use update_status / set_artifact / set_block_state for
        semantic mutations.  This method is here only to satisfy the
        abstract base class."""
        raise NotImplementedError(
            "TaskRun does not support generic update; use update_status, "
            "set_artifact, or set_block_state"
        )

    @_mutates_run
    def request_cancel(self, run_id: str) -> Optional[TaskRun]:
        """Set the soft-cancel flag on a running run."""
        run = self.get(run_id)
        if not run:
            return None
        run.cancel_requested = True
        run.updated_at = now_ms()
        self._write_json(self._run_file(run_id), run.model_dump())
        return run

    @_mutates_run
    def mark_held(
        self, run_id: str, reason: str = "",
        block_id: str = "", error: Optional[str] = None,
        faults: Optional[dict] = None, gate_reason: Optional[str] = None,
    ) -> Optional[TaskRun]:
        """Record that a run stopped on an infrastructure fault.

        Distinct from ``update_status(run_id, "held")`` only in that it
        also persists the fault kind and the block the run reached, so
        a later continuation does not have to infer the resume point
        from block_states.  Deliberately does NOT run the
        partial-reclassification pass: "partial" describes how much
        work got done, whereas "held" describes why it stopped, and
        collapsing the two would lose the actionable half (the
        infrastructure needs fixing, not the card).

        ``faults`` is the aggregate from infra_gate.summarize — the
        breadth of the collapse, written ONCE here rather than
        incremented per fault, because this class does unguarded
        read-modify-write and concurrent siblings would lose writes.
        """
        run = self.get(run_id)
        if not run:
            return None
        run.status = "held"  # type: ignore[assignment]
        run.held_reason = reason or None
        # A branch of a parallel is never a resume point (body-order
        # replay); the hold names the parallel the resume will target.
        run.held_at_block_id = self._resumable_hold_block(run, block_id or None)
        if faults:
            run.held_faults = faults
        if gate_reason:
            run.held_gate_reason = gate_reason
        if error:
            run.error = error
        run.completed_at = now_ms()
        run.updated_at = now_ms()
        self._write_json(self._run_file(run_id), run.model_dump())
        # Same reason as update_status: a hold is the single most important
        # transition for the sidebar to reflect promptly, and it rewrites a
        # file in place rather than adding one.
        try:
            from ..utils.run_status_index import invalidate_for
            invalidate_for(str(self.runs_dir))
        except Exception:  # noqa: BLE001
            pass
        self._touch_source_conversation(run)
        return run

    @_mutates_run
    def mark_aborted(
        self, run_id: str, error: Optional[str] = None,
    ) -> Optional[TaskRun]:
        """Record a force-stop: the user interrupted a run whose executor
        was inside a block and not coming back to a boundary.

        Written as ``held`` with reason ``user_abort`` rather than
        ``cancelled`` because the point of a force-stop is to restart in
        place: ``held`` + ``held_at_block_id`` is exactly the record the
        recovery banner turns into "resume from here", so the interrupted
        block is redone and every completed block is replayed from disk.
        ``cancel_requested`` is set too, so an executor that outlives
        this write (a sibling process, or a coroutine that has not
        unwound yet) still stops at its next boundary instead of running
        on and later overwriting the hold with its own verdict.

        A no-op on a run that is already terminal: the coroutine's own
        CancelledError handler and the cancel endpoint both call this,
        and whichever arrives second must not clobber the first.
        """
        run = self.get(run_id)
        if not run:
            return None
        if run.status in TERMINAL_RUN_STATUSES:
            return run
        block_id = (
            self._innermost_running_block(run) or run.held_at_block_id or ""
        )
        run.cancel_requested = True
        run.updated_at = now_ms()
        self._write_json(self._run_file(run_id), run.model_dump())
        return self.mark_held(
            run_id, reason="user_abort", block_id=block_id,
            error=error or (
                "Force-stopped by the user while a block was in flight; "
                "the interrupted block will be redone on resume."
            ),
        )

    @_mutates_run
    def request_pause(self, run_id: str) -> Optional[TaskRun]:
        """Set the soft-pause flag on a run.  Status is NOT flipped to
        "paused" here — the executor does that when it actually reaches
        the next boundary (via block_executor._wait_if_paused), so the
        run reads "running" (pending) until the hold takes effect."""
        run = self.get(run_id)
        if not run:
            return None
        run.pause_requested = True
        run.updated_at = now_ms()
        self._write_json(self._run_file(run_id), run.model_dump())
        return run

    @_mutates_run
    def request_resume(self, run_id: str) -> Optional[TaskRun]:
        """Clear the soft-pause flag.  The executor's wait-loop observes
        this at its next poll and restores status to "running"."""
        run = self.get(run_id)
        if not run:
            return None
        run.pause_requested = False
        # Drop any unspent step credit.  Resume means "run to
        # completion", so a leftover budget must not survive to let a
        # later re-pause silently slip a boundary.
        run.step_budget = 0
        run.updated_at = now_ms()
        self._write_json(self._run_file(run_id), run.model_dump())
        return run

    @_mutates_run
    def request_step(self, run_id: str, count: int = 1) -> Optional[TaskRun]:
        """Grant ``count`` boundary crossings to a paused run.

        Leaves ``pause_requested`` set, which is what distinguishes a
        step from a resume: the executor's wait-loop spends one credit
        to pass the boundary it is holding at, then holds again at the
        next one.  Credits accumulate, so calling this three times
        advances three boundaries.

        Also sets ``pause_requested`` if it was clear, so stepping a
        freely-running run is meaningful: it will advance to the next
        boundary and hold there rather than being a no-op.  Without
        this, a step on a running run would only be observed if the run
        happened to already be paused.
        """
        run = self.get(run_id)
        if not run:
            return None
        run.pause_requested = True
        run.step_budget = max(0, run.step_budget) + max(1, int(count))
        run.updated_at = now_ms()
        self._write_json(self._run_file(run_id), run.model_dump())
        return run

    @_mutates_run
    def consume_step(self, run_id: str) -> bool:
        """Spend one step credit if any remain.  Returns True if spent.

        Called from ``block_executor._wait_if_paused`` when it finds the
        pause flag set: a True return means "cross this one boundary
        and keep holding afterwards".  The decrement is persisted so
        the credit cannot be double-spent by a subsequent poll.

        Not atomic across processes — two executors sharing a run file
        could in principle both read the same credit.  Acceptable
        because a run's executor coroutine is single and process-local
        (see mark_active/is_active), so there is only ever one consumer.
        """
        run = self.get(run_id)
        if not run or run.step_budget <= 0:
            return False
        run.step_budget = run.step_budget - 1
        run.updated_at = now_ms()
        self._write_json(self._run_file(run_id), run.model_dump())
        return True

    # ---- human-in-the-loop (Ask) -----------------------------------

    def _invalidate_status_index(self) -> None:
        """Nudge the sidebar's cached status projection.

        Same reason mark_held does it: an Ask transition is one a reader must
        see promptly, because it is the one status that is waiting on THEM.
        Rewrites a file in place rather than adding one, which the index's
        mtime scan would otherwise miss.
        """
        try:
            from ..utils.run_status_index import invalidate_for
            invalidate_for(str(self.runs_dir))
        except Exception:  # noqa: BLE001
            pass

    @_mutates_run
    def open_ask(
        self, run_id: str, block_id: str, question: str = "",
        choices: Optional[List[str]] = None,
    ) -> Optional[TaskRun]:
        """Record an open question and flip the run to awaiting_input."""
        run = self.get(run_id)
        if not run:
            return None
        run.pending_ask = {
            "block_id": block_id,
            "question": question,
            "choices": list(choices or []),
            "opened_at": now_ms(),
        }
        run.status = "awaiting_input"  # type: ignore[assignment]
        run.updated_at = now_ms()
        self._write_json(self._run_file(run_id), run.model_dump())
        self._invalidate_status_index()
        self._touch_source_conversation(run)
        return run

    @_mutates_run
    def close_ask(self, run_id: str) -> Optional[TaskRun]:
        """Clear the open question and return the run to running.

        The status write is conditional on the run still being
        awaiting_input, because this is also called on the cancel path, where
        the run is on its way to cancelled and must not be walked back to
        running on the way out.
        """
        run = self.get(run_id)
        if not run:
            return None
        run.pending_ask = None
        if run.status == "awaiting_input":
            run.status = "running"  # type: ignore[assignment]
        run.updated_at = now_ms()
        self._write_json(self._run_file(run_id), run.model_dump())
        self._invalidate_status_index()
        self._touch_source_conversation(run)
        return run

    @_mutates_run
    def record_ask_answer(
        self, run_id: str, block_id: str, decision: str = "approve",
        answer: str = "", answered_by: str = "",
    ) -> Optional[TaskRun]:
        """Record a human answer against an Ask block.  First answer wins.

        First-answer-wins is load-bearing rather than defensive.  A double
        click, a retried request, or a resume of a run that already acted on
        an answer must not be able to change what the run was told: a second
        answer would either be silently discarded, or silently override a
        decision already acted upon, which is worse.
        """
        run = self.get(run_id)
        if not run:
            return None
        answers = dict(run.ask_answers or {})
        if block_id in answers:
            return run
        answers[block_id] = {
            "decision": decision,
            "answer": answer,
            "answered_by": answered_by,
            "answered_at": now_ms(),
        }
        run.ask_answers = answers
        run.updated_at = now_ms()
        self._write_json(self._run_file(run_id), run.model_dump())
        self._invalidate_status_index()
        return run

    # ---- operator steer notes ---------------------------------------
    #
    # The record side of app/utils/task_steer.  Delivery goes over the
    # feedback channel; these three methods only track each note's fate.

    @_mutates_run
    def enqueue_steer(
        self, run_id: str, block_id: str, index: Optional[int], text: str,
        hold: bool = False,
    ) -> Optional[Dict[str, Any]]:
        """Record a queued note against ``(block_id, index)``; returns it."""
        from ..utils.task_steer import new_steer_note, trim_notes
        run = self.get(run_id)
        if not run:
            return None
        note = new_steer_note(
            block_id, index, text, hold=hold, created_at=now_ms(),
        )
        run.steer_notes = trim_notes(list(run.steer_notes or []) + [note])
        run.updated_at = now_ms()
        self._write_json(self._run_file(run_id), run.model_dump())
        self._invalidate_status_index()
        self._touch_source_conversation(run)
        return note

    @_mutates_run
    def mark_steer_delivered(
        self, run_id: str, block_id: str, index: Optional[int],
    ) -> Optional[Dict[str, Any]]:
        """Settle the OLDEST queued note for a target as delivered.

        FIFO because the executor's ``feedback_delivered`` chunk carries
        no id, and the pending list it drains is itself FIFO, so the
        oldest queued note is the one that was just injected.
        """
        from ..utils.task_steer import next_queued
        run = self.get(run_id)
        if not run:
            return None
        notes = [dict(n) for n in (run.steer_notes or [])]
        target = next_queued(notes, block_id, index)
        if target is None:
            return None
        target["status"] = "delivered"
        target["delivered_at"] = now_ms()
        run.steer_notes = notes
        run.updated_at = now_ms()
        self._write_json(self._run_file(run_id), run.model_dump())
        self._invalidate_status_index()
        return target

    @_mutates_run
    def expire_steers(
        self, run_id: str, block_id: str, index: Optional[int],
    ) -> List[Dict[str, Any]]:
        """Every still-queued note for a target becomes expired.

        Called when the block's stream ends: there is no further model
        round to deliver into, and leaving them ``queued`` would tell the
        operator the block might still read them.
        """
        from ..utils.task_steer import queued_for
        run = self.get(run_id)
        if not run:
            return []
        notes = [dict(n) for n in (run.steer_notes or [])]
        expired = queued_for(notes, block_id, index)
        if not expired:
            return []
        for n in expired:
            n["status"] = "expired"
        run.steer_notes = notes
        run.updated_at = now_ms()
        self._write_json(self._run_file(run_id), run.model_dump())
        self._invalidate_status_index()
        return expired

    # ---- live-run registry -----------------------------------------
    #
    # Two layers.  ``_active_runs`` is process-local and answers "is the
    # executor coroutine in THIS process" (the cancel endpoint's
    # question).  The executor lock (flock; a byte-range lock on Windows,
    # see file_locking) answers the question the startup
    # reconciler needs, "does ANY live process own this run": several
    # ziya servers can share one ~/.ziya, and a freshly started one used
    # to sweep a sibling's healthy in-flight run to "failed" on the
    # theory that a live row must be a zombie (run d2c18548, 2026-09-16).
    # The OS drops the lock when its holder dies, so a crashed
    # owner's lock is simply not held and the row reconciles as before.

    def _lock_file(self, run_id: str) -> Path:
        return contained_path(self.runs_dir, f"{run_id}.lock")

    def mark_active(self, run_id: str) -> None:
        """Record that ``run_id``'s executor coroutine is alive in this
        process and take its cross-process executor lock.  Called from
        the start of ``_run`` in the launch path."""
        self._active_runs.add(run_id)
        if run_id in self._run_locks:
            return
        fd = None
        try:
            self.runs_dir.mkdir(parents=True, exist_ok=True)
            fd = os.open(
                str(self._lock_file(run_id)), os.O_RDWR | os.O_CREAT, 0o600
            )
            if not lock_exclusive(fd, blocking=False):
                raise BlockingIOError("held by another process")
            self._run_locks[run_id] = fd
        except OSError as e:
            if fd is not None:
                try:
                    os.close(fd)
                except OSError:
                    pass
            logger.warning(
                f"Could not take executor lock for run {run_id[:8]}: {e}"
            )

    def mark_inactive(self, run_id: str) -> None:
        """Drop ``run_id`` from the live-run set and release its lock.
        Called from the ``finally`` block of ``_run`` so the entry is
        removed even if the executor errors out."""
        self._active_runs.discard(run_id)
        fd = self._run_locks.pop(run_id, None)
        if fd is None:
            return
        try:
            os.close(fd)  # closing the descriptor releases the flock
        except OSError:
            pass
        try:
            self._lock_file(run_id).unlink()
        except OSError:
            pass

    def is_active(self, run_id: str) -> bool:
        """Return True iff ``run_id``'s executor is currently running
        in this process."""
        return run_id in self._active_runs

    def executor_alive(self, run_id: str) -> bool:
        """Return True iff some live process, this one or a sibling,
        holds ``run_id``'s executor lock.

        False when there is no lock file, or when the file exists but
        nobody holds it (the owner exited or crashed).  The probe opens
        its own descriptor: flock locks are per open-file-description,
        and Windows locks per handle, so this conflicts with a holder
        even in-process.
        """
        if run_id in self._run_locks:
            return True
        try:
            fd = os.open(str(self._lock_file(run_id)), os.O_RDONLY)
        except OSError:
            return False
        try:
            return not lock_exclusive(fd, blocking=False)
        except OSError:
            return True
        finally:
            os.close(fd)  # releases the probe lock if we got it

    # ---- startup reconciliation -----------------------------------

    def reconcile_stale_runs(
        self, restart_held: Optional[List[dict]] = None,
    ) -> int:
        """Sweep on-disk runs and reconcile any live row that no running
        process owns (see ``executor_alive``): a row left behind by a
        server lifetime that ended has no executor behind it.
        Every such row becomes "held": a restart is an infrastructure
        fault, not a verdict on the work, and "held" is the status the
        recovery banner and resume-from-block flow are built around.
        Idempotent.
        Safe to call at startup before any new runs are launched.

        ``restart_held``, when given, receives one ``{run_id, was,
        last_active_ms}`` per run this call held for ``server_restart``:
        its status and last write before the hold.  The caller resumes
        those (app/agents/task_run_restart_resume.py).

        Returns the count of runs reconciled.
        """
        reconciled = 0
        _now = now_ms()
        live = ("running", "queued", "paused", "awaiting_input")
        files = sorted(self.runs_dir.glob("*.json")) if self.runs_dir.exists() else []
        for run_file in files:
            # The status is read from the raw record and only a live run is
            # built into a TaskRun.  ``list()`` validated and held every run
            # of the project's history (527 MB in one project) to find the
            # few that are live; the records it kept drove a 1.1 s full
            # garbage collection at startup.
            data = self._read_json(run_file)
            if not data or data.get("status") not in live:
                continue
            try:
                run = TaskRun(**normalize_run_record(data))
            except (ValueError, TypeError) as e:
                logger.warning(f"Skipping corrupt task run {run_file}: {e}")
                continue
            if self.executor_alive(run.id):
                # A live process owns this run: this server is a sibling
                # sharing ~/.ziya, not the successor of a dead one.
                logger.info(
                    f"Run {run.id[:8]} has a live executor elsewhere; not reconciling"
                )
                continue
            if run.status == "awaiting_input":
                # A run waiting on a human is not a crashed run.  An Ask can
                # legitimately be open for days, so the restart that ends a
                # server lifetime is expected to outlive it, and reconciling
                # it to "failed" would discard a run that had done all of its
                # work and was one answer from finishing.  For a release
                # sweep that means the commits are made and the tag is not.
                #
                # "held" keeps it resumable AND keeps the question on the
                # record, and the answer endpoint still accepts on a held
                # run, so "answer, then resume" replays to the Ask block and
                # finds it settled rather than asking twice.
                run.status = "held"  # type: ignore[assignment]
                pending = run.pending_ask or {}
                run.held_at_block_id = (
                    pending.get("block_id") or run.held_at_block_id
                )
                run.held_reason = "awaiting_human_input"
                run.error = (
                    "The server restarted while this run was waiting for "
                    "a human answer.  Answer the open question, then "
                    "resume from the block it names."
                )
            else:
                # Same shape as mark_held: the recovery banner keys on
                # status == "held" plus held_at_block_id.  Reconciling to
                # "failed" left block_states at running/queued, so
                # firstFailedBlock found nothing and the only visible
                # control was Restart, which discards every banked block.
                run.status = "held"  # type: ignore[assignment]
                run.held_reason = "server_restart"
                run.held_at_block_id = (
                    self._innermost_running_block(run) or run.held_at_block_id
                )
                run.error = (
                    "Run did not survive a server restart.  The executor "
                    "was terminated mid-flight; this record was "
                    "reconciled at the next server start.  Completed "
                    "blocks and banked iterations are kept; resume from "
                    "the block it stopped in."
                )
                if restart_held is not None:
                    restart_held.append({
                        "run_id": run.id, "was": data.get("status"),
                        "last_active_ms": run.updated_at,
                    })
            run.cancel_requested = False
            run.pause_requested = False
            if run.completed_at is None:
                run.completed_at = _now
            run.updated_at = _now
            self._write_json(self._run_file(run.id), run.model_dump())
            reconciled += 1
        return reconciled

    @staticmethod
    def _innermost_running_block(run: TaskRun) -> Optional[str]:
        """The block the executor was inside when it died: the running
        block with the LATEST started_at.  A group and the leaf it is
        executing are both "running"; the leaf started later, and it is
        the leaf a resume should target so the banner can name where
        a mid-loop resume lands.

        That rule assumes one line of execution.  Under a parallel
        fan-out several leaves are running at once and "latest started"
        names one arbitrary sibling, whose retry replays the others as
        empty markers.  When the card snapshot shows more than one
        in-flight leaf, the hold is placed at the block whose retry
        covers all of them (see resume_targets.concurrent_resume_block).
        """
        best_id, best_t = None, -1.0
        running: List[str] = []
        for bid, st in (run.block_states or {}).items():
            if st.status != "running":
                continue
            running.append(bid)
            t = st.started_at or 0.0
            if t >= best_t:
                best_id, best_t = bid, t
        root = (run.card_snapshot or {}).get("root")
        if root and len(running) > 1:
            try:
                from ..utils.resume_targets import concurrent_resume_block
                fanout = concurrent_resume_block(root, running)
            except Exception as exc:  # noqa: BLE001 — fall back, never fail the hold
                logger.debug(f"concurrent_resume_block failed: {exc}")
                fanout = None
            if fanout:
                return fanout
        return TaskRunStorage._resumable_hold_block(run, best_id)

    @staticmethod
    def _resumable_hold_block(
        run: TaskRun, block_id: Optional[str],
    ) -> Optional[str]:
        """``block_id``, raised out of any enclosing ``parallel``.

        The resume path never targets inside a parallel: it resumes the
        outermost one and replays its finished branches
        (resume_targets.banked_parallel_children).  Holding at a branch
        would make the banner offer "Retry <branch>" for an action that
        actually resumes the parallel.  The faulting branch stays on
        record in ``held_faults``.  Unchanged without a card snapshot, and
        for a callee block, which is not in this run's own tree.
        """
        root = (run.card_snapshot or {}).get("root")
        if not root or not block_id:
            return block_id
        try:
            from ..utils.resume_targets import (
                find_resume_target, outermost_parallel_ancestor,
            )
            outer = outermost_parallel_ancestor(root, block_id)
        except Exception as exc:  # noqa: BLE001 — never fail a hold
            logger.debug(f"_resumable_hold_block failed: {exc}")
            return block_id
        if not outer:
            return block_id
        return find_resume_target(root, outer) or outer

    @_mutates_run
    def append_iteration_summary(
        self, run_id: str, block_id: str, summary: IterationSummary,
    ) -> None:
        """Append a summary to the given block's iteration_summaries list.
        Called once per iteration of a Repeat block."""
        run = self.get(run_id)
        if not run:
            return
        state = run.block_states.get(block_id)
        if state is None:
            return
        state.iteration_summaries.append(summary)
        run.block_states[block_id] = state
        run.updated_at = now_ms()
        self._write_json(self._run_file(run_id), run.model_dump())

    @_mutates_run
    def seed_replayed_iterations(
        self, run_id: str, block_id: str, summaries: List[IterationSummary],
        block_type: str = "repeat",
        create_if_missing: bool = False,
    ) -> None:
        """Install a resumed loop's replayed prefix in one write.

        Called at launch, before the executor coroutine is scheduled, so
        it cannot race the executor's own ``append_iteration_summary``
        calls — both rewrite the whole run file, so an interleaving would
        drop one side's records entirely.

        Existing summaries are preserved and the merged list is sorted by
        index, so this is safe to call on a block that already has
        records even though the launch path never does.  A same-index
        collision keeps the EXECUTED record: a summary this run produced
        is a better description of it than one carried from a prior
        attempt.
        """
        if not summaries:
            return
        run = self.get(run_id)
        if not run:
            return
        state = run.block_states.get(block_id)
        if state is None and create_if_missing:
            # A resume point inside a CALLED card has no state at launch:
            # _seed_block_states walks only the caller's tree, and the
            # callee's blocks are not seeded until the Call executes.
            # Returning here dropped the entire replayed prefix for
            # precisely the shape that banks the most work — a wide
            # parallel fan-out inside a Call — and the loss is not
            # cosmetic: the NEXT resume selects which iterations to bank
            # by reading these summaries, so their absence makes it
            # re-run work whose artifacts it is holding.
            #
            # Gated on an explicit opt-in rather than done unconditionally:
            # storage cannot tell a legitimate callee block from a stale or
            # misspelled id, and minting state for the latter puts a
            # phantom row in the run map for a block no card contains.  The
            # launch path passes True because its caller has already
            # resolved the id against the card snapshot AND the call
            # snapshots — so existence is established before storage is
            # asked to record it.
            state = TaskRunBlockState(
                block_id=block_id, block_type=block_type, status="queued",
            )
            run.block_states[block_id] = state
        if state is None:
            logger.debug(
                f"seed_replayed_iterations: block {block_id} not seeded; "
                f"skipping {len(summaries)} replayed records"
            )
            return
        executed = {s.index for s in state.iteration_summaries}
        merged = list(state.iteration_summaries) + [
            s for s in summaries if s.index not in executed
        ]
        merged.sort(key=lambda s: s.index)
        state.iteration_summaries = merged
        run.block_states[block_id] = state
        run.updated_at = now_ms()
        self._write_json(self._run_file(run_id), run.model_dump())

    def _attempt_file(self, base: Path, attempt: int) -> Path:
        """Attempt 1 keeps the historical name; a re-run gets ``_a<N>``."""
        if attempt and attempt > 1:
            return base.with_name(f"{base.stem}_a{int(attempt)}{base.suffix}")
        return base

    def _latest_attempt_file(self, base: Path) -> Path:
        """The highest-attempt file for an iteration (attempt 1 if none)."""
        best, best_n = base, 1
        for p in base.parent.glob(f"{base.stem}_a*{base.suffix}"):
            tail = p.stem[len(base.stem) + 2:]
            if tail.isdigit() and int(tail) > best_n:
                best, best_n = p, int(tail)
        return best

    def write_iteration_artifact(
        self, run_id: str, block_id: str, index: int, artifact: Artifact,
        pass_key: Optional[str] = None, attempt: int = 1,
    ) -> None:
        """Persist the full Artifact for a single iteration to disk.
        Each iteration file is small (~10KB typical), scales linearly
        with retained iterations (failures + first 50 passes per
        Repeat).  See design/task-cards.md §Iteration result storage.

        Uses the encryption-aware _write_json() helper (same as every
        other TaskRunStorage write) so iteration artifacts fall under
        the "session_data" ALE category instead of being written as
        plaintext JSON [PenPal #43, CWE-311]."""
        path = self._attempt_file(
            self._iteration_file(run_id, block_id, index, pass_key), attempt)
        path.parent.mkdir(parents=True, exist_ok=True)
        self._write_json(path, artifact.model_dump(mode="json"))

    def read_iteration_artifact(
        self, run_id: str, block_id: str, index: int,
        pass_key: Optional[str] = None, attempt: Optional[int] = None,
    ) -> Optional[Artifact]:
        """An iteration's artifact; the HIGHEST attempt unless one is named.

        Highest by default because every caller asks "what was this
        iteration's result" (resume banking, the run inspector), and a
        re-run that passed supersedes the first attempt that came up short.
        """
        base = self._iteration_file(run_id, block_id, index, pass_key)
        path = (self._latest_attempt_file(base) if attempt is None
                else self._attempt_file(base, attempt))
        try:
            data = self._read_json(path)
            if data is None:
                return None
            return Artifact(**normalize_artifact(data))
        except (TypeError, ValueError) as e:
            logger.warning(f"Could not read iteration artifact {path}: {e}")
            return None

    def delete(self, run_id: str) -> bool:
        run_file = self._run_file(run_id)
        # Also clean up the per-iteration directory if it exists.
        iter_dir = self.runs_dir / run_id
        if iter_dir.exists() and iter_dir.is_dir():
            try:
                for sub in iter_dir.rglob("*"):
                    if sub.is_file():
                        sub.unlink()
                for sub in sorted(iter_dir.rglob("*"), reverse=True):
                    if sub.is_dir():
                        sub.rmdir()
                iter_dir.rmdir()
            except OSError as e:
                logger.warning(f"Could not remove iteration dir for {run_id}: {e}")
        if not run_file.exists():
            return False
        run_file.unlink()
        try:
            from app.utils.tool_result_store import cleanup
            cleanup(run_id=run_id)
        except Exception:
            logger.warning("Retained-result cleanup failed after run deletion", exc_info=True)
        try:
            self._lock_file(run_id).unlink()
        except OSError:
            pass
        return True
