"""``JobManager``: launch, re-attach, wait on, kill and record managed jobs.

design/job-runner.md.  Lives in the Ziya server process; holds no pipes to
any job.  Everything it knows about a running job it reads from the job
directory ``<project>/.ziya/jobs/<job_id>/`` that ``ziya-jobwrap`` writes:

  job.json       owner, command, cwd, declared outputs, limits, the policy
                 decision, wrapper pid + its process start time
  journal.jsonl  output records (shadow journal format)
  status.json    written by the wrapper at spawn (pgid) and at exit

Security: a job is admitted only by ``app.jobs.policy.check`` (the shell
tool's own allowlist + write checker + task grants, all or nothing, with
background operators refused on top).  The child env is the shell tool's
credential-stripped env.  Killing always targets the process GROUP.  The
job directory is in ``SERVER_ONLY_PATHS``, so tools cannot edit a record.
"""
from __future__ import annotations

import asyncio
import contextvars
import functools
import hashlib
import json
import os
import secrets
import signal
import subprocess
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any, Dict, List, Optional

from app.utils.logging_utils import logger

DEFAULT_MAX_RUNTIME_S = 6 * 3600
UNGRANTED_MAX_RUNTIME_S = 24 * 3600
MAX_JOBS_PER_OWNER = 8
MAX_JOBS_PER_USER = 64
KILL_GRACE_S = 10.0
_KILL_SIGNAL = getattr(signal, "SIGKILL", signal.SIGTERM)
# A jobs directory's modification time is trusted by scan() only once it is
# this old: some filesystems stamp to the second.
SCAN_STAMP_SETTLE_NS = 2_000_000_000
WAIT_CAP_S = 3600
# How often a waiter checks whether the job's wrapper died without writing
# an exit.  A normal exit is seen at once, from the journal; this only
# bounds how late a lost job is noticed.
LOST_CHECK_S = 2.0


def _positive_int_env(name: str, default: int) -> int:
    raw = (os.environ.get(name) or "").strip()
    if raw:
        try:
            if int(raw) > 0:
                return int(raw)
        except ValueError:
            pass
        logger.warning(f"{name}={raw!r} is not a positive integer - ignoring")
    return default


def max_jobs_per_user() -> int:
    """Jobs that may run at once on this server, over every project and
    owner.  ``ZIYA_JOBS_MAX_RUNNING`` (a positive integer) replaces the
    default; it is read at each ``job_start``."""
    return _positive_int_env("ZIYA_JOBS_MAX_RUNNING", MAX_JOBS_PER_USER)


def max_jobs_per_owner() -> int:
    """Jobs one conversation, or one Task block of a run, may have running
    at once.  ``ZIYA_JOBS_MAX_PER_OWNER`` (a positive integer) replaces the
    default; it is read at each ``job_start``.  The per-user limit still
    applies on top of it."""
    return _positive_int_env("ZIYA_JOBS_MAX_PER_OWNER", MAX_JOBS_PER_OWNER)


# A wait spends most of its lifetime sleeping, not doing work. Never park
# the default executor (shared with interactive handlers) on these polls.
# Bound threads to the live-job limit; excess observers queue just as they
# did on the default pool. One pool serves all managers and event loops.
_WAIT_EXECUTOR = ThreadPoolExecutor(
    max_workers=max_jobs_per_user(), thread_name_prefix="ziya-job-wait",
)


# Job tool calls (start, status, read, kill) wait for the first scan of a
# project's job directories and read job files.  On the loop's default
# executor a burst of them held nearly every worker (16 and 21 of them in
# two stall reports of 2026-12-21, most in ``start`` waiting for one
# scan), while nothing else could start a ``to_thread`` job for 3 s.
CALL_POOL_WORKERS = 16
_CALL_EXECUTOR = ThreadPoolExecutor(
    max_workers=CALL_POOL_WORKERS, thread_name_prefix="ziya-job-call",
)


async def call_async(fn, *args, **kwargs):
    """``fn(*args, **kwargs)`` on the job pool, with the caller's context
    (as ``asyncio.to_thread`` gives it)."""
    ctx = contextvars.copy_context()
    return await asyncio.get_running_loop().run_in_executor(
        _CALL_EXECUTOR, functools.partial(ctx.run, fn, *args, **kwargs))


class JobError(Exception):
    def __init__(self, code: str, msg: str):
        super().__init__(msg)
        self.code = code


def _jobs_root(project_root: str) -> Path:
    return Path(project_root) / ".ziya" / "jobs"


IMPORT_ERROR_HINT = ("the job ran with a clean environment; inherit_env=True keeps Ziya's interpreter")
_IMPORT_ERROR_RE = None
IMPORT_HINT_HEAD_LINES = 200


def _journal_head_matches(journal: Path, max_lines: int = IMPORT_HINT_HEAD_LINES) -> bool:
    """True when an import error appears in the first ``max_lines`` output
    lines of a job journal (spec §6.1)."""
    global _IMPORT_ERROR_RE
    import re
    if _IMPORT_ERROR_RE is None:
        _IMPORT_ERROR_RE = re.compile(r"ModuleNotFoundError|ImportError: |No module named")
    seen = 0
    try:
        with open(journal, "r", encoding="utf-8", errors="replace") as fh:
            for raw in fh:
                try:
                    rec = json.loads(raw)
                except ValueError:
                    continue
                if not isinstance(rec, dict) or rec.get("t") != "output":
                    continue
                for line in str(rec.get("text") or "").splitlines():
                    if _IMPORT_ERROR_RE.search(line):
                        return True
                    seen += 1
                    if seen >= max_lines:
                        return False
    except OSError:
        return False
    return False


_READ_CHUNK = 1 << 16
_O_BINARY = getattr(os, "O_BINARY", 0)


def _read_json(path: Path) -> Optional[Dict[str, Any]]:
    """A job record, read with ``os.open``, ``os.read`` and ``os.close``.

    Each system call gives up the GIL, and beside busy threads getting it
    back is what a scan of job directories spends its time on.  ``open()``
    makes several more calls per file than these three.  A record is
    smaller than one chunk, so it is one read.
    """
    try:
        fd = os.open(path, os.O_RDONLY | _O_BINARY)
    except OSError:
        return None
    try:
        parts = []
        while True:
            chunk = os.read(fd, _READ_CHUNK)
            parts.append(chunk)
            if len(chunk) < _READ_CHUNK:
                break
    except OSError:
        return None
    finally:
        os.close(fd)
    try:
        data = json.loads(b"".join(parts))
    except ValueError:
        return None
    return data if isinstance(data, dict) else None


def _write_json(path: Path, data: Dict[str, Any]) -> None:
    tmp = path.with_suffix(path.suffix + ".tmp")
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(data, f, indent=1, sort_keys=True)
    os.chmod(tmp, 0o600)
    os.replace(tmp, path)


# psutil, imported once: the module, or False when it cannot be imported.
# A failed ``import`` inside a function searches sys.path again on every
# call, under the import lock.  Seventeen job waiters did that 5 times a
# second each (stall report of 2026-12-06, a venv without psutil).
_PSUTIL: Any = None


def _psutil() -> Any:
    global _PSUTIL
    if _PSUTIL is None:
        try:
            import psutil
            _PSUTIL = psutil
        except ImportError as e:
            _PSUTIL = False
            logger.warning(f"psutil cannot be imported ({e}); a job whose wrapper pid "
                           "was reused is not detected on re-attach")
    return _PSUTIL or None


def _pid_start_time(pid: int) -> Optional[float]:
    """Process start time, the pid-reuse guard for re-attach."""
    psutil = _psutil()
    if psutil is None:
        return None
    try:
        return float(psutil.Process(pid).create_time())
    except Exception:  # noqa: BLE001 -- gone, or no permission
        return None


def _pid_alive(pid: int) -> bool:
    if sys.platform == "win32":
        # os.kill(pid, 0) is no probe on Windows: it reports recently
        # exited pids as alive and raises OSError (winerror 87) for
        # unknown pids, so ask psutil, which is already a hard
        # dependency.
        psutil = _psutil()
        try:
            psutil.Process(pid)
            return True
        except Exception:  # noqa: BLE001 -- gone, or no permission
            return False
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def _killpg(pgid: int, sig: int) -> bool:
    if sys.platform == "win32":
        # No process groups on Windows; the wrapper records the child's
        # pid as the pgid.  taskkill /T reaches the tree it started.
        done = subprocess.run(
            ["taskkill", "/F", "/T", "/PID", str(pgid)],
            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        return done.returncode == 0
    try:
        os.killpg(pgid, sig)
        return True
    except (ProcessLookupError, PermissionError):
        return False


def _group_alive(pgid: int) -> bool:
    if sys.platform == "win32":
        return _pid_alive(pgid)
    try:
        os.killpg(pgid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True


def _sha256(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


class Job:
    """In-memory view of one job directory.  All durable state is on disk."""

    def __init__(self, job_dir: Path, meta: Dict[str, Any],
                 root_real: Optional[str] = None):
        self.dir = job_dir
        self.meta = meta
        # Resolved once: list() compares it for every job on every sidebar
        # poll, and realpath is an lstat per path component.  A scan passes
        # the root it has resolved already, for the jobs recorded under it.
        self.root_real = root_real or os.path.realpath(meta.get("project_root", ""))
        # Final state, once known.  An exited job cannot change again, so the
        # sidebar poll must not re-read status.json for it on every tick.
        self._final: Optional[Dict[str, Any]] = None
        # (stamp, parsed) of status.json as last read by _status().
        self._status_seen: Optional[tuple] = None
        # Serialises this job's exit record.  Hashing its declared outputs
        # can take minutes; under the manager's lock that held up every job
        # call on the server.
        self._exit_lock = threading.Lock()

    @property
    def id(self) -> str:
        return self.meta["job_id"]

    @property
    def journal_path(self) -> Path:
        return self.dir / "journal.jsonl"

    def status_file(self) -> Optional[Dict[str, Any]]:
        return _read_json(self.dir / "status.json")

    def _status(self) -> Dict[str, Any]:
        """status.json, parsed again only when the file was replaced.

        The wrapper writes it by rename (at spawn and at exit), so a new
        status is a new inode.  A running job is asked for its state by
        every listing and every ``start``; unchanged, that is one ``stat``
        where it was an open, a read, a close and a parse, each giving up
        the GIL (stall report of 2026-12-21: 31 workers in these reads).
        """
        path = self.dir / "status.json"
        try:
            st = os.stat(path)
        except OSError:
            self._status_seen = None
            return {}
        stamp = (st.st_mtime_ns, st.st_size, st.st_ino)
        seen = self._status_seen
        if seen is not None and seen[0] == stamp:
            return seen[1]
        data = _read_json(path)
        if data is None:
            self._status_seen = None        # unreadable now; tried again
            return {}
        self._status_seen = (stamp, data)
        return data

    def state(self) -> Dict[str, Any]:
        """running / exited / lost, judged from status.json and the wrapper pid,
        with what the exit registered (design/dataset-reuse.md §9)."""
        out = self._state()
        if out.get("state") in ("exited", "lost") and (self.meta.get("outputs") or
                                                       "registration" in self.meta):
            out.update(registration_fields(self.meta))
        return out

    def _state(self) -> Dict[str, Any]:
        if self._final is not None:
            return dict(self._final)
        st = self._status()
        pid = int(self.meta.get("wrapper_pid") or 0)
        owner = self.meta.get("owner") or {}
        out: Dict[str, Any] = {"job_id": self.id, "label": self.meta.get("label"),
                               "command": self.meta.get("command"), "cwd": self.meta.get("cwd"),
                               "owner": owner, "pid": pid,
                               "conversation_id": self.meta.get("conversation_id") or owner.get("conversation_id"),
                               "pgid": st.get("pgid"), "started_at": self.meta.get("started_at")}
        if st.get("state") == "exited":
            out.update(state="exited", exit_code=st.get("exit_code"), signal=st.get("signal"),
                       duration_s=st.get("duration_s"), reason=st.get("reason"),
                       peak_rss_bytes=st.get("peak_rss_bytes"), ended_at=st.get("ended_at"))
            self._final = dict(out)
            return out
        alive = pid > 0 and _pid_alive(pid)
        if alive:
            recorded = self.meta.get("wrapper_start_time")
            now_start = _pid_start_time(pid)
            # A different process wearing this pid is not our wrapper.
            if recorded is not None and now_start is not None and abs(now_start - float(recorded)) > 2.0:
                alive = False
        if alive:
            out.update(state="running",
                       runtime_s=round(time.time() - float(self.meta.get("started_at") or time.time()), 1))
        else:
            out.update(state="lost", exit_code=None,
                       reason="wrapper exited without writing a status (killed -9, reboot, or crash)")
        return out


class JobManager:
    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._jobs: Dict[str, Job] = {}
        self._scanned_roots: set = set()
        # project root -> mtime of its jobs directory at the last scan that
        # attached everything in it.
        self._scan_stamp: Dict[str, int] = {}
        # project root -> lock held by the one thread scanning it.
        self._scan_locks: Dict[str, threading.Lock] = {}
        # Jobs this process reaps: their exit record and dataset registration
        # are written by the reaper thread, so job_wait does not do them.
        self._reaping: set = set()

    # -- discovery / re-attach ------------------------------------------------

    def _scan_lock(self, real: str) -> threading.Lock:
        with self._lock:
            lock = self._scan_locks.get(real)
            if lock is None:
                lock = self._scan_locks[real] = threading.Lock()
            return lock

    def scan(self, project_root: str) -> int:
        """Re-attach every job directory under a project (startup, or first use).

        One thread scans a root at a time.  A caller that waited for
        another's scan then finds the directory unchanged and returns.
        """
        real = os.path.realpath(project_root)
        with self._scan_lock(real):
            return self._scan(project_root, real)

    def _scan(self, project_root: str, real: str) -> int:
        root = _jobs_root(project_root)
        n = 0
        if not root.is_dir():
            self._scanned_roots.add(real)
            return 0
        # A job directory is added to or removed from ``root`` only by
        # creating or deleting an entry, which changes its modification
        # time.  Unchanged since a complete scan: nothing new to attach.
        # The spawn supervisor scans for every conversation it watches on
        # every pass, and listing 1,000+ entries each time kept a
        # default-executor worker busy (stall reports of 2026-12-08).
        try:
            stamp = root.stat().st_mtime_ns
        except OSError:
            stamp = None
        if stamp is not None and self._scan_stamp.get(real) == stamp:
            return 0
        complete = True
        unrecorded: List[Job] = []
        # The ids held when the scan starts, read once.  Taking the lock per
        # directory made every scanning thread queue on it once per entry.
        with self._lock:
            known = set(self._jobs)
        # Unsorted: each directory is looked up by name, so order does not
        # matter, and this runs per watched conversation per supervisor pass.
        for d in root.iterdir():
            # A job directory is named for its id, and a job already held is
            # not attached again, so its record need not be read.  The spawn
            # supervisor scans for every conversation it watches on every
            # pass; in a project with 1,099 job directories that was 1,099
            # file reads each time.
            if d.name in known:
                continue
            if not d.is_dir():
                continue
            meta = _read_json(d / "job.json")
            if not meta or not meta.get("job_id"):
                # Being created by another server: its record is written
                # after the directory, which does not change root's mtime.
                complete = False
                continue
            # Built outside the manager's lock, and asked for its state
            # here: for an exited job that reads status.json once and keeps
            # the result.  Left to the callers, every one of them that came
            # after a restart read every job's status.json itself (20
            # callers made 2,859 reads for 429 jobs; stall report of
            # 2026-12-21 with over twenty workers in those reads).
            job = Job(d, meta, root_real=real if meta.get("project_root") == real else None)
            try:
                job.state()
            except Exception as e:  # noqa: BLE001 -- the job is attached all the same
                logger.debug(f"job {meta['job_id']}: state at attach failed: {e}")
            with self._lock:
                if meta["job_id"] not in self._jobs:
                    self._jobs[meta["job_id"]] = job
                    n += 1
                    if _needs_exit_record(meta):
                        unrecorded.append(job)
        if (complete and stamp is not None
                and time.time_ns() - stamp > SCAN_STAMP_SETTLE_NS):
            self._scan_stamp[real] = stamp
        else:
            self._scan_stamp.pop(real, None)
        self._scanned_roots.add(real)
        if unrecorded:
            threading.Thread(target=self._reconcile, args=(unrecorded,),
                             name="job-exit-reconcile", daemon=True).start()
        return n

    def _reconcile(self, jobs: List["Job"]) -> None:
        for job in jobs:
            try:
                st = job.state()
                if st["state"] in ("exited", "lost"):
                    self._record_exit(job, st, hint=False)
            except Exception as e:  # noqa: BLE001 -- one job never stops the others
                logger.warning(f"job {job.id}: exit reconcile failed: {e}")

    def _ensure_scanned(self, project_root: str) -> None:
        """Scan a root the first time it is used.

        Every caller that arrived before the first scan had finished used to
        start a scan of its own: ``_scanned_roots`` is set when one ends.
        Stall reports of 2026-12-21: 16 to 30 workers at once in ``scan``
        for six minutes, queued on the manager's lock once per directory
        each, and no ``to_thread`` job could start for 3 to 7 s.  Now they
        wait for the one scan and return.
        """
        real = os.path.realpath(project_root)
        if real in self._scanned_roots:
            return
        with self._scan_lock(real):
            if real not in self._scanned_roots:
                self._scan(project_root, real)

    def get(self, job_id: str, project_root: Optional[str] = None) -> Job:
        if project_root:
            self._ensure_scanned(project_root)
        with self._lock:
            job = self._jobs.get(job_id)
        if job is None:
            raise JobError("not_found", f"no job {job_id!r}")
        return job

    def list(self, project_root: Optional[str] = None,
             owner: Optional[Dict[str, Any]] = None) -> List[Dict[str, Any]]:
        want = os.path.realpath(project_root) if project_root else None
        if project_root:
            self._ensure_scanned(project_root)
        with self._lock:
            jobs = list(self._jobs.values())
        out = []
        for j in jobs:
            if want is not None and j.root_real != want:
                continue
            if owner and not _owner_matches(j.meta.get("owner") or {}, owner):
                continue
            out.append(j.state())
        return out

    def _running_jobs(self, pred) -> List[Dict[str, Any]]:
        with self._lock:
            jobs = list(self._jobs.values())
        out = []
        for j in jobs:
            if not pred(j):
                continue
            st = j.state()
            if st["state"] == "running":
                out.append({**st, "project_root": j.meta.get("project_root")})
        return out

    def _running(self, pred) -> int:
        return len(self._running_jobs(pred))

    # -- launch -----------------------------------------------------------------

    def start(self, command: str, *, project_root: str, cwd: Optional[str] = None,
              outputs: Optional[List[str]] = None, max_runtime_s: Optional[float] = None,
              label: Optional[str] = None, owner: Optional[Dict[str, Any]] = None,
              task_scope: Optional[Dict[str, Any]] = None,
              conversation_id: Optional[str] = None,
              keep_awake: bool = False, inherit_env: bool = False) -> Dict[str, Any]:
        """Admit, prepare and spawn a job.  Raises ``JobError`` on refusal;
        on refusal nothing has been created and nothing runs."""
        from app.jobs import policy

        project_root = os.path.realpath(project_root)
        if not os.path.isdir(project_root):
            raise JobError("bad_request", f"project root is not a directory: {project_root}")
        self._ensure_scanned(project_root)
        cwd = os.path.realpath(os.path.join(project_root, cwd)) if cwd else project_root
        if not os.path.isdir(cwd):
            raise JobError("bad_request", f"cwd is not a directory: {cwd}")
        outputs = [str(o) for o in (outputs or []) if str(o).strip()]
        owner = dict(owner or {})

        # Runtime cap: default 6 h, up to 24 h; longer needs a task-scope grant.
        limit = UNGRANTED_MAX_RUNTIME_S
        granted = (task_scope or {}).get("job_max_runtime_s") if isinstance(task_scope, dict) else None
        try:
            if granted and float(granted) > 0:
                limit = max(limit, float(granted))
        except (TypeError, ValueError):
            pass
        runtime = float(max_runtime_s) if max_runtime_s else float(DEFAULT_MAX_RUNTIME_S)
        if runtime <= 0:
            raise JobError("bad_request", "max_runtime_s must be positive")
        if runtime > limit:
            raise JobError("limit", f"max_runtime_s {runtime:.0f} exceeds the {limit:.0f} s ceiling "
                                    "(a longer run needs a task-scope job_max_runtime_s grant)")

        # 1. Policy, all or nothing, before anything is created.
        decision, shell_env = policy.check(command, project_root=project_root, outputs=outputs,
                                           task_scope=task_scope)
        if not decision.allowed:
            raise JobError("refused", decision.reason
                           + (f"\n\n⚠️ {decision.clamp_notice}" if decision.clamp_notice else ""))

        # 2. Limits.
        # One pass: both limits are counted from the same states.  With a
        # pass per limit, the owner's own jobs were asked for theirs twice.
        running = self._running_jobs(lambda j: True)
        owner_cap = max_jobs_per_owner()
        if owner and sum(1 for st in running
                         if _owner_matches(st.get("owner") or {}, owner)) >= owner_cap:
            raise JobError("limit", f"{owner_cap} jobs already running for this owner. "
                                    "ZIYA_JOBS_MAX_PER_OWNER sets the limit")
        cap = max_jobs_per_user()
        if len(running) >= cap:
            raise JobError("limit", f"{cap} jobs already running" + _describe_running(running))

        # 3. Declared outputs: create parents (a trailing slash means the dir itself).
        resolved_outputs: List[str] = []
        for out in outputs:
            target = out if os.path.isabs(out) else os.path.join(project_root, out)
            is_dir = out.endswith("/")
            os.makedirs(target if is_dir else os.path.dirname(target) or project_root, exist_ok=True)
            resolved_outputs.append(os.path.realpath(target.rstrip("/")))

        # 4. Job directory and record.
        job_id = "job_" + secrets.token_hex(6)
        job_dir = _jobs_root(project_root) / job_id
        job_dir.mkdir(parents=True, exist_ok=False)
        os.chmod(job_dir, 0o700)
        meta: Dict[str, Any] = {
            "job_id": job_id, "label": label or command[:60], "command": command,
            "project_root": project_root, "cwd": cwd, "outputs": resolved_outputs,
            "declared_outputs": outputs, "max_runtime_s": runtime, "owner": owner,
            "conversation_id": conversation_id, "started_at": time.time(),
            # The card root inside a Task Card block (the ledger's project);
            # the reaper thread has no request context to find it.
            "dataset_root": _dataset_root(project_root),
            "policy": {"segments": decision.segments, "task_scope_used": decision.task_scope_used,
                       "yolo": decision.yolo, "fingerprint": decision.policy_fingerprint,
                       "inherit_env": bool(inherit_env)},
        }

        # 5. Spawn the wrapper, detached, under the shell tool's child env
        # (scrubbed of Ziya's interpreter environment unless inherit_env).
        env = policy.child_env(shell_env, project_root=project_root, cwd=cwd, job_id=job_id,
                               conversation_id=conversation_id, inherit_env=bool(inherit_env),
                               max_runtime_s=runtime)
        # The stdlib-only wrapper needs no package import path. Any path
        # injected here would also affect the job's own Python commands.
        from app.jobs import wrap
        argv = [sys.executable, os.path.abspath(wrap.__file__),
                "--job-dir", str(job_dir), "--cwd", cwd,
                "--max-runtime", str(runtime), "--", command]
        try:
            proc = subprocess.Popen(argv, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                                    stderr=subprocess.DEVNULL, cwd=cwd, env=env,
                                    start_new_session=True, close_fds=True,
                                    creationflags=(subprocess.CREATE_NO_WINDOW
                                                   if sys.platform == "win32" else 0))
        except OSError as e:
            try:
                job_dir.rmdir()
            except OSError:
                pass
            raise JobError("spawn_failed", str(e))
        meta["wrapper_pid"] = proc.pid
        meta["wrapper_start_time"] = _pid_start_time(proc.pid)
        # Keep-awake (design: Keep-awake).  Bound to the wrapper pid, so the
        # inhibitor exits on its own when the job does; recorded so kill()
        # can release it early and the caller can see whether it is held.
        awake: Dict[str, Any] = {}
        if keep_awake:
            from app.jobs import inhibit
            awake = inhibit.acquire(proc.pid, meta["label"])
            meta["keep_awake"] = awake.get("keep_awake")
            meta["inhibitor_pid"] = awake.get("inhibitor_pid")
        _write_json(job_dir / "job.json", meta)
        job = Job(job_dir, meta)
        with self._lock:
            self._jobs[job_id] = job
        # The wrapper is a child of this process until it exits; reap it in
        # the background so it never lingers as a zombie.
        # The same thread writes the exit record and registers the outputs,
        # from job.json, so nobody has to wait on the job for them.
        self._reaping.add(job_id)
        threading.Thread(target=self._reap, args=(job, proc), name=f"jobwrap-reap-{job_id}",
                         daemon=True).start()
        logger.info(f"🧵 job {job_id} started: {command[:80]!r} (pid {proc.pid})")
        return {"job_id": job_id, "pid": proc.pid, "journal": str(job.journal_path),
                "label": meta["label"], "max_runtime_s": runtime, "outputs": resolved_outputs,
                **({k: v for k, v in awake.items() if k in ("keep_awake", "detail")})}

    # -- wait / read ------------------------------------------------------------

    async def wait_async(self, job_id: str, *, cancelled=None, **kwargs) -> Dict[str, Any]:
        """Observe on the wait pool, preserving request context and wait semantics.

        Cancelling the await abandons only the observer, never the job. A
        queued future is cancelled by asyncio; a running poll sees the stop
        event at its next slice instead of occupying a worker until timeout.
        """
        stop = threading.Event()
        ctx = contextvars.copy_context()

        def stopped() -> bool:
            return stop.is_set() or (cancelled is not None and cancelled())

        call = functools.partial(ctx.run, self.wait, job_id, cancelled=stopped, **kwargs)
        try:
            return await asyncio.get_running_loop().run_in_executor(_WAIT_EXECUTOR, call)
        finally:
            stop.set()

    def wait(self, job_id: str, *, until: Optional[List[str]] = None, pattern: Optional[str] = None,
             lines: int = 5, quiet_ms: int = 800, from_seq: Optional[int] = None,
             timeout_s: float = 240.0, max_tail_records: int = 100,
             project_root: Optional[str] = None, cancelled=None) -> Dict[str, Any]:
        from app.shadow.journal import JournalReader, compile_search_pattern, searchable_text
        from app.utils.journal_wait import PollWaiter, parse_wait_request, wait_on_journal
        job = self.get(job_id, project_root)
        timeout_ms = int(max(0.0, min(float(timeout_s), WAIT_CAP_S)) * 1000)
        spec, err = parse_wait_request(
            {"until": until or ["exit"], "cmd_seq": 1, "pattern": pattern, "lines": lines,
             # A job's journal is its own (one command), so a first wait with no
             # from_seq replays it whole; the shadow default (start at the tail)
             # would silently drop output that landed before the call.
             "quiet_ms": quiet_ms, "from_seq": from_seq if from_seq is not None else 1,
             "timeout_ms": timeout_ms,
             "max_tail_records": max_tail_records},
            cap_ms=WAIT_CAP_S * 1000, max_tail_records=500, compile_pattern=compile_search_pattern)
        if err is not None:
            raise JobError(*err)
        reader = JournalReader(str(job.journal_path))
        last_check = [float("-inf")]

        def stopped() -> Optional[str]:
            # The caller gave way (the user sent a message); the job runs on.
            # Checked every PollWaiter slice (0.2 s).
            if cancelled is not None and cancelled():
                return "user_message"
            # An exit record is the normal end; this catches a wrapper that
            # died without writing one.  Every LOST_CHECK_S, not every
            # slice: each check reads status.json and probes the pid.
            t = time.monotonic()
            if t - last_check[0] < LOST_CHECK_S:
                return None
            last_check[0] = t
            st = job.state()
            return "lost" if st["state"] == "lost" else None

        result = wait_on_journal(reader, spec, waiter=PollWaiter(0.2),
                                 searchable_text=searchable_text, stopped=stopped)
        state = job.state()
        # The wrapper writes the journal's exit record before status.json
        # (app/jobs/wrap.py): give the status file a moment to follow.
        deadline = time.monotonic() + STATUS_RACE_S
        while (result.get("reason") == "exit" and state["state"] == "running"
               and time.monotonic() < deadline):
            time.sleep(0.05)
            state = job.state()
        result["state"] = state["state"]
        if state["state"] == "exited":
            result["exit_code"] = state.get("exit_code")
            result["still_running"] = False
            result["obs_id"] = self._exit_record(job, state)
            if "outputs_missing" in job.meta:
                result["outputs_missing"] = list(job.meta["outputs_missing"])
            if job.meta.get("outputs") or "registration" in job.meta:
                result.update(registration_fields(job.meta))
        elif state["state"] == "lost":
            result["still_running"] = False
        return result

    def import_error_hint(self, job_id: str, project_root: Optional[str] = None) -> Optional[str]:
        """The §6.1 hint for a job that may have failed for want of Ziya's
        interpreter: it exited non-zero, ran with the clean environment, and
        an import error appears in the first 200 lines of its journal."""
        try:
            job = self.get(job_id, project_root)
            st = job.state()
            if st.get("state") != "exited" or st.get("exit_code") in (None, 0):
                return None
            if (job.meta.get("policy") or {}).get("inherit_env"):
                return None
            return IMPORT_ERROR_HINT if _journal_head_matches(job.journal_path) else None
        except Exception:  # noqa: BLE001 -- a hint never breaks the call it decorates
            return None

    def read(self, job_id: str, *, from_seq: int = 1, max_records: int = 500,
             search: Optional[str] = None, project_root: Optional[str] = None) -> Dict[str, Any]:
        from app.shadow.journal import JournalReader
        job = self.get(job_id, project_root)
        reader = JournalReader(str(job.journal_path))
        if search:
            return {"records": reader.search(search, max_hits=min(max_records, 100)), "mode": "search"}
        return {**reader.read(from_seq, max_records), "mode": "page"}

    # -- kill -------------------------------------------------------------------

    def kill(self, job_id: str, *, project_root: Optional[str] = None,
             reason: str = "killed") -> Dict[str, Any]:
        """TERM the process group, KILL after the grace period.  Always the
        group: a surviving grandchild is exactly what _popen_group guards."""
        job = self.get(job_id, project_root)
        state = job.state()
        if state["state"] != "running":
            return {**state, "killed": False}
        wrapper = int(state.get("pid") or 0)
        pgid = int(state.get("pgid") or 0)
        # A wrapper that has just been spawned has not yet written its pgid,
        # and has not yet installed its TERM handler either: signalling it now
        # kills it with the default disposition, before it has started the
        # command or can write a status, and the job reads as "lost".  Give it
        # a moment to report the group (it does so right after spawning the
        # child) so the kill reaches the whole tree and is recorded as an exit.
        deadline = time.monotonic() + 2.0
        while not pgid and time.monotonic() < deadline and _pid_alive(wrapper):
            time.sleep(0.05)
            pgid = int((job.status_file() or {}).get("pgid") or 0)
        # The wrapper relays TERM to its group; signal it directly too so a
        # wrapper that has not yet written pgid still dies.
        if pgid:
            _killpg(pgid, signal.SIGTERM)
        if wrapper:
            try:
                os.kill(wrapper, signal.SIGTERM)
            except OSError:
                # Gone, or (Windows) TerminateProcess could not open it.
                pass
        deadline = time.monotonic() + KILL_GRACE_S
        while time.monotonic() < deadline:
            if job.state()["state"] != "running" and not (pgid and _group_alive(pgid)):
                break
            time.sleep(0.1)
        if pgid and _group_alive(pgid):
            _killpg(pgid, _KILL_SIGNAL)
        if wrapper and _pid_alive(wrapper):
            try:
                os.kill(wrapper, _KILL_SIGNAL)
            except OSError:
                pass
        time.sleep(0.2)
        final = job.state()
        if final["state"] == "running":
            final["state"] = "lost"
        final.setdefault("reason", reason)
        final["killed"] = True
        if final["state"] == "exited":
            final["obs_id"] = self._record_exit(job, final)
        if job.meta.get("inhibitor_pid"):
            from app.jobs import inhibit
            inhibit.release(job.meta.get("inhibitor_pid"))
        logger.info(f"🧵 job {job_id} killed ({reason})")
        return final

    def kill_owned(self, owner: Dict[str, Any], reason: str) -> List[str]:
        """Kill every running job whose owner matches (block end, run end/cancel)."""
        with self._lock:
            jobs = list(self._jobs.values())
        killed = []
        for j in jobs:
            if _owner_matches(j.meta.get("owner") or {}, owner) and j.state()["state"] == "running":
                try:
                    self.kill(j.id, reason=reason)
                    killed.append(j.id)
                except JobError:
                    pass
        return killed

    # -- ledger -----------------------------------------------------------------

    def _reap(self, job: Job, proc: "subprocess.Popen") -> None:
        """Wait for the wrapper, then write the exit record and register the
        outputs (design/dataset-reuse.md §9).  Runs on the reaper thread."""
        try:
            proc.wait()
            deadline = time.monotonic() + STATUS_RACE_S
            st = job.state()
            while st["state"] == "running" and time.monotonic() < deadline:
                time.sleep(0.05)
                st = job.state()
            if st["state"] in ("exited", "lost"):
                self._record_exit(job, st)
        except Exception as e:  # noqa: BLE001 -- the reaper must never raise
            logger.warning(f"job {job.id}: exit record on reap failed: {e}")
        finally:
            self._reaping.discard(job.id)

    def _exit_record(self, job: Job, state: Dict[str, Any]) -> Optional[str]:
        """The obs id for a waiter.  A job this process reaps is recorded by
        its reaper: wait briefly for it, else report ``registration:
        pending``.  Any other job (its wrapper outlived a server) is recorded
        here, as before."""
        job_id = getattr(job, "id", None)
        if job_id in self._reaping:
            deadline = time.monotonic() + REGISTRATION_WAIT_S
            while job_id in self._reaping and time.monotonic() < deadline:
                time.sleep(0.05)
            return job.meta.get("obs_id")
        return self._record_exit(job, state)

    def _record_exit(self, job: Job, state: Dict[str, Any], hint: bool = True) -> Optional[str]:
        """One observation per job exit, then the job's outputs as datasets.

        Recorded as an ``inline`` observation (the store attests only
        single-file / dataset results); the hashes are computed here from
        bytes the runner read.  Idempotent: the obs id and the registration
        are stored in job.json.  Everything comes from job.json, so this
        runs on the reaper thread with no request context.
        """
        if job.meta.get("obs_id") and not _needs_registration(job.meta):
            return job.meta["obs_id"]
        with job._exit_lock:
            if not job.meta.get("obs_id"):
                self._observe_exit(job, state)
            if _needs_registration(job.meta):
                self._register_outputs(job, state, hint=hint)
            return job.meta.get("obs_id")

    def _register_outputs(self, job: Job, state: Dict[str, Any], hint: bool) -> None:
        try:
            from app.utils import dataset_jobs
            reg = dataset_jobs.register_outputs(job.meta, exit_code=state.get("exit_code"),
                                                lost=state.get("state") == "lost")
            out_hint = dataset_jobs.output_hint(job.meta) if hint else None
        except Exception as e:  # noqa: BLE001 -- registration never breaks the exit record
            logger.warning(f"job {job.id}: output registration failed: {e}")
            reg, out_hint = {"registration": "failed", "registration_error": str(e)}, None
        job.meta.update(reg)
        if out_hint:
            job.meta["output_hint"] = out_hint
        _write_json(job.dir / "job.json", job.meta)

    def _observe_exit(self, job: Job, state: Dict[str, Any]) -> None:
        try:
            from app.utils.evidence.service import ledger_root, task_context
            from app.utils.evidence.store import ledger_for
            present, missing = [], []
            for p in job.meta.get("outputs") or []:
                path = Path(p)
                if path.is_file():
                    present.append({"path": p, "sha256": _sha256(path), "bytes": path.stat().st_size})
                elif path.is_dir():
                    files = sorted(str(f) for f in path.rglob("*") if f.is_file())
                    present.append({"path": p, "dir": True, "files": len(files),
                                    "sha256": hashlib.sha256(
                                        "".join(_sha256(Path(f)) for f in files[:10000]).encode()).hexdigest()})
                else:
                    missing.append(p)
            inline = {"job_id": job.id, "command": job.meta.get("command"), "cwd": job.meta.get("cwd"),
                      "exit_code": state.get("exit_code"), "signal": state.get("signal"),
                      "duration_s": state.get("duration_s"), "reason": state.get("reason"),
                      "outputs": present, "outputs_missing": missing}
            prov = {"via": "job", **task_context(job.meta.get("conversation_id")),
                    **{k: v for k, v in (job.meta.get("owner") or {}).items() if v}}
            led = ledger_for(job.meta.get("dataset_root")
                             or ledger_root(job.meta["project_root"]) or job.meta["project_root"])
            rec = led.record_observation("command", argv=["sh", "-c", job.meta.get("command", "")],
                                         path=job.meta.get("cwd"), inline=inline, provenance=prov)
            job.meta["obs_id"] = rec["id"]
            job.meta["outputs_missing"] = missing
            _write_json(job.dir / "job.json", job.meta)
        except Exception as e:  # noqa: BLE001 -- the ledger must never break job_wait
            logger.warning(f"job {job.id}: ledger observation failed: {e}")


# Seconds wait() and the reaper give status.json to follow the journal's exit
# record, and that wait() gives a registration that is about to finish.
STATUS_RACE_S = 2.0
REGISTRATION_WAIT_S = 5.0
# Exited jobs older than this whose exit nobody recorded are left alone.
RECONCILE_MAX_AGE_S = 14 * 86_400
_REGISTRATION_KEYS = ("datasets", "outputs_skipped", "registration", "output_hint")


def _dataset_root(project_root: str) -> str:
    try:
        from app.utils.evidence.service import ledger_root
        return ledger_root(project_root) or project_root
    except Exception:  # noqa: BLE001
        return project_root


def _needs_registration(meta: Dict[str, Any]) -> bool:
    return meta.get("registration") not in ("done", "failed")


def _needs_exit_record(meta: Dict[str, Any]) -> bool:
    return (bool(meta.get("outputs")) and _needs_registration(meta)
            and time.time() - float(meta.get("started_at") or 0) < RECONCILE_MAX_AGE_S)


def registration_fields(meta: Dict[str, Any]) -> Dict[str, Any]:
    """What a job result says about its outputs as datasets."""
    out = {k: meta[k] for k in _REGISTRATION_KEYS if k in meta}
    out.setdefault("registration", "pending")
    out.setdefault("datasets", [])
    return out


def _describe_running(running: List[Dict[str, Any]], shown: int = 8) -> str:
    """Where the jobs counted against the per-user limit are.

    That limit spans every project and every owner this server knows.
    job_status and the job rail show one conversation's jobs and the sidebar
    leaves out jobs a Task Card run started, so a refusal that gave only the
    number could not be checked against anything the caller can see.
    """
    by_root: Dict[str, int] = {}
    for st in running:
        root = str(st.get("project_root") or "?")
        by_root[root] = by_root.get(root, 0) + 1

    def one(st: Dict[str, Any]) -> str:
        owner = st.get("owner") or {}
        who = (f"Task Card run {str(owner['run_id'])[:8]}" if owner.get("run_id")
               else f"conversation {str(owner.get('conversation_id') or '?')[:8]}")
        minutes = int(float(st.get("runtime_s") or 0) // 60)
        return f"{st['job_id']} ({who}, {minutes} min) {str(st.get('label') or '')[:40]!r}"

    oldest = sorted(running, key=lambda s: float(s.get("started_at") or 0))[:shown]
    more = len(running) - len(oldest)
    return (" on this server. The limit counts every project, conversation and Task Card run; "
            "job_status and the job rail show one conversation's. By project: "
            + ", ".join(f"{root}: {n}" for root, n in sorted(by_root.items(), key=lambda kv: -kv[1]))
            + ". Longest running: " + "; ".join(one(s) for s in oldest)
            + (f"; and {more} more" if more > 0 else "")
            + ". Stop one with job_kill(job_id=...). ZIYA_JOBS_MAX_RUNNING sets the limit")


def _owner_matches(have: Dict[str, Any], want: Dict[str, Any]) -> bool:
    """Every key in ``want`` matches; a run-level filter matches all its blocks."""
    return all(str(have.get(k)) == str(v) for k, v in want.items() if v)


_MANAGER: Optional[JobManager] = None
_MANAGER_LOCK = threading.Lock()


def get_job_manager() -> JobManager:
    global _MANAGER
    with _MANAGER_LOCK:
        if _MANAGER is None:
            _MANAGER = JobManager()
        return _MANAGER
