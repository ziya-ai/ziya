"""Event-loop / executor stall watchdog.

Diagnostic for "the server serves nothing" episodes.  A daemon thread pings
the asyncio loop once a second with ``call_soon_threadsafe`` and reads the
loop's default ``ThreadPoolExecutor`` (the pool every ``asyncio.to_thread``
shares).  On uvloop, which the server runs on, the executor cannot be read,
so the thread submits a trivial job to it instead and times how long it
waits to start.  When the loop fails to answer within ``threshold`` seconds, or the
executor has queued work with every worker busy for that long, it logs one
report per episode: the trigger, the executor census, and every thread's
Python stack via ``sys._current_frames()``.

Why not the alternatives:

* ``py-spy`` segfaulted the server on macOS before the stall (2026-10-08).
* ``faulthandler.register(SIGUSR1, all_threads=True)`` dumps from a C
  signal handler without the GIL and crashed the process on its second use
  while formatting another thread's frame -- documented as not safe against
  running threads.
* ``loop.set_debug(True)`` (ZIYA_DEBUG_LOOP) instruments every callback and
  slowed startup enough to change what was being measured.

``sys._current_frames()`` takes the GIL like any Python code, so it cannot
run while another thread holds the GIL in C -- but the stalls seen so far
(inline ``ssl.read``, ``os.walk``) all release it, and a pure-Python loop
yields every switch interval.  It therefore cannot crash the process and
cannot miss the cases that matter.

Enabled by ``ZIYA_STALL_DUMP=<seconds>`` (the threshold); unset = off.
Each report is logged and also appended to ``<ZIYA_HOME>/logs/stalls.log``
(see ``append_report``), with a header naming the time, pid and build, so
reports need not be copied out of the console.
"""
from __future__ import annotations

import asyncio
import gc
import os
import sys
import threading
import time
import traceback
from collections import deque
from pathlib import Path
from typing import Callable, Dict, List, Optional

from app.utils.logging_utils import logger

PING_INTERVAL_S = 1.0
STALL_LOG_NAME = "stalls.log"
# At this size the log is renamed to stalls.log.1 (replacing an older one).
STALL_LOG_MAX_BYTES = 20 * 1024 * 1024


def stall_log_path() -> Path:
    from app.utils.paths import get_ziya_home
    return Path(get_ziya_home()) / "logs" / STALL_LOG_NAME


def _build() -> str:
    try:
        from importlib.metadata import version
        return version("ziya")
    except Exception:  # noqa: BLE001 -- a header field, never a failure
        return "?"


def append_report(text: str, path: Optional[Path] = None,
                  max_bytes: int = STALL_LOG_MAX_BYTES) -> Optional[Path]:
    """Append one report to the stall log; returns the path, or None when it
    could not be written (the report is still logged).  One write per
    report, with O_APPEND, so servers sharing a home do not interleave."""
    try:
        path = Path(path) if path is not None else stall_log_path()
        path.parent.mkdir(parents=True, exist_ok=True)
        try:
            if path.stat().st_size >= max_bytes:
                os.replace(path, path.with_name(path.name + ".1"))
        except FileNotFoundError:
            pass
        header = (f"===== {time.strftime('%Y-%m-%dT%H:%M:%S%z')} pid={os.getpid()} "
                  f"build={_build()} exe={sys.executable}\n")
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
        with os.fdopen(fd, "a", encoding="utf-8") as f:
            f.write(header + text.rstrip("\n") + "\n\n")
        return path
    except Exception:  # noqa: BLE001 -- the watchdog must never raise
        return None


def executor_census(loop) -> Dict[str, Optional[int]]:
    """Live threads, max workers and queued items of ``loop``'s default
    executor.  ``asyncio.to_thread`` and ``run_in_executor(None, ...)`` both
    use it; a non-zero queue with ``live == max`` means new offloaded work --
    chat listings aside, that is most of the request path -- is waiting for
    a worker, which from the browser is indistinguishable from a hang."""
    ex = getattr(loop, "_default_executor", None)
    if ex is None:
        return {"created": 0, "max_workers": None, "live_threads": None, "queue_depth": None}
    try:
        live = len(getattr(ex, "_threads", ()) or ())
    except Exception:  # noqa: BLE001 -- CPython internals; degrade, never raise
        live = None
    try:
        depth = ex._work_queue.qsize()
    except Exception:  # noqa: BLE001
        depth = None
    return {"created": 1, "max_workers": getattr(ex, "_max_workers", None),
            "live_threads": live, "queue_depth": depth}


def format_all_stacks(main_ident: Optional[int] = None) -> str:
    """Every thread's stack, main thread first, named where possible."""
    names = {t.ident: t.name for t in threading.enumerate()}
    frames = sys._current_frames()
    order = sorted(frames, key=lambda i: (i != main_ident, names.get(i, "")))
    out: List[str] = []
    for ident in order:
        label = names.get(ident, "?")
        tag = " (event loop)" if ident == main_ident else ""
        out.append(f"--- thread {label} 0x{ident:x}{tag}")
        out.extend(line.rstrip("\n") for line in traceback.format_stack(frames[ident]))
    return "\n".join(out)


class GcPauses:
    """How long recent garbage collections took, from ``gc.callbacks``.

    A collection holds the GIL from start to end, in whichever thread's
    allocation triggered it.  While it runs the loop cannot run a callback
    and no thread's stack shows it: the loop thread has no Python frame and
    the collecting thread is shown at an ordinary line (stall report of
    2026-12-06, which could not be attributed).

    Wall time is not collecting time: finalizers run inside the collection,
    and one that releases the GIL waits to get it back.  A 7,830 ms
    "generation 0" collection was reported among ~300 threads (2026-12-07),
    so the collecting thread's own CPU time is recorded beside it.
    """

    def __init__(self) -> None:
        self._started: Optional[tuple] = None     # (monotonic, thread_time)
        self._pauses: deque = deque(maxlen=256)   # (ended_at, seconds, generation, cpu)

    def __call__(self, phase: str, info: Dict) -> None:
        now = time.monotonic()
        if phase == "start":
            self._started = (now, time.thread_time())
        elif self._started is not None:
            began, cpu = self._started
            self._pauses.append((now, now - began, info.get("generation"),
                                 time.thread_time() - cpu))
            self._started = None

    def longest_since(self, since: float) -> Optional[tuple]:
        """``(seconds, generation, cpu_seconds)`` of the longest collection
        that ended at or after ``since``; None when there was none."""
        hits = [(secs, gen, cpu) for ended, secs, gen, cpu in list(self._pauses) if ended >= since]
        return max(hits, key=lambda h: h[0]) if hits else None


class StallWatchdog:
    """See module docstring.  ``emit`` receives the report text (test seam)."""

    def __init__(self, loop, threshold_s: float, *,
                 emit: Optional[Callable[[str], None]] = None,
                 ping_interval_s: float = PING_INTERVAL_S,
                 main_ident: Optional[int] = None,
                 log_path: Optional[Path] = None):
        self.loop = loop
        self.threshold = float(threshold_s)
        self.ping_interval = ping_interval_s
        self.log_path = log_path
        self.emit = emit or self._default_emit
        self.main_ident = main_ident if main_ident is not None else threading.main_thread().ident
        self._stop = threading.Event()
        self._thread: Optional[threading.Thread] = None
        self.reports = 0
        # Executor probe (see _probe_executor): the outstanding job's
        # "started" flag and the time the loop handed it to the executor.
        self._probe_done: Optional[threading.Event] = None
        self._probe_submitted: Optional[float] = None
        self._gc = GcPauses()

    def start(self) -> "StallWatchdog":
        gc.callbacks.append(self._gc)
        self._thread = threading.Thread(target=self._run, name="ziya-stall-watchdog", daemon=True)
        self._thread.start()
        return self

    def stop(self) -> None:
        self._stop.set()
        try:
            gc.callbacks.remove(self._gc)
        except ValueError:
            pass

    def _default_emit(self, text: str) -> None:
        """Log the report and append it to the stall log."""
        where = append_report(text, self.log_path)
        logger.warning(text + (f"\n(appended to {where})" if where else ""))

    # -- internals -------------------------------------------------------

    def _ping(self) -> Optional[float]:
        """Seconds until the loop runs a trivial callback; None if it did not
        answer within the threshold."""
        done = threading.Event()
        t0 = time.monotonic()
        try:
            self.loop.call_soon_threadsafe(done.set)
        except RuntimeError:  # loop closed
            return None
        return (time.monotonic() - t0) if done.wait(self.threshold) else None

    def _probe_executor(self) -> float:
        """Seconds the default executor has held a trivial job without
        starting it; 0.0 while it is keeping up.

        Used when the census cannot be read.  uvloop keeps its default
        executor in a C attribute, so on the loop the server runs on the
        census is always empty and a full executor went unreported.  One
        probe is outstanding at a time.  Its clock starts when the loop
        submits it, so time spent waiting on a parked loop is not counted.
        """
        done = self._probe_done
        if done is not None and done.is_set():
            self._probe_done = done = None
            self._probe_submitted = None
        if done is None:
            done = threading.Event()

            def _submit() -> None:
                try:
                    self.loop.run_in_executor(None, done.set)
                    self._probe_submitted = time.monotonic()
                except Exception:  # noqa: BLE001 -- loop or executor shutting down
                    done.set()

            try:
                self.loop.call_soon_threadsafe(_submit)
            except RuntimeError:  # loop closed
                return 0.0
            self._probe_done = done
            return 0.0
        submitted = self._probe_submitted
        return 0.0 if submitted is None else time.monotonic() - submitted

    def _run(self) -> None:
        in_episode = False
        saturated_since: Optional[float] = None
        mark = (time.monotonic(), time.process_time())
        while not self._stop.wait(self.ping_interval):
            if self.loop.is_closed():
                return
            # The window the report describes: CPU the whole process used
            # in it tells a loop starved of the GIL (about one CPU-second
            # per second) from one blocked outside Python (about none).
            # It starts when the previous ping ended, not when this one is
            # sent: a collection that holds the GIL also holds up this
            # thread's wake-up, and would end before a later start.
            window_start, cpu_start = mark
            latency = self._ping()
            mark = (time.monotonic(), time.process_time())
            census = executor_census(self.loop)
            depth, live, mx = census["queue_depth"], census["live_threads"], census["max_workers"]
            saturated = bool(depth) and live is not None and mx is not None and live >= mx
            now = time.monotonic()
            if saturated:
                saturated_since = saturated_since or now
            else:
                saturated_since = None
            stalled_exec = saturated_since is not None and now - saturated_since >= self.threshold
            stalled_loop = latency is None
            # No readable census (uvloop): ask the executor to run a job.
            probe_wait = self._probe_executor() if mx is None else 0.0
            stalled_probe = probe_wait >= self.threshold

            if not (stalled_loop or stalled_exec or stalled_probe):
                in_episode = False
                continue
            if in_episode:
                continue  # one report per episode
            in_episode = True
            self.reports += 1
            why = []
            if stalled_loop:
                why.append(f"event loop did not run a callback within {self.threshold:.0f}s")
            if stalled_exec:
                why.append(f"default executor saturated for {now - saturated_since:.0f}s "
                           f"({live}/{mx} workers busy, {depth} queued)")
            if stalled_probe:
                why.append(f"default executor did not start a job for {probe_wait:.0f}s "
                           f"(every to_thread worker is busy; the stacks below show with what)")
            # On uvloop the census is empty because the executor cannot be
            # read, not because none exists; say so instead of 'created': 0.
            shown = census if mx is not None else (
                f"not readable on this loop (uvloop); a probe job waited "
                f"{probe_wait:.0f}s to start")
            wall = time.monotonic() - window_start
            cpu = time.process_time() - cpu_start
            pause = self._gc.longest_since(window_start)
            collected = ("none" if pause is None else
                         f"{pause[0] * 1000:.0f} ms, {pause[2] * 1000:.0f} ms of it CPU in "
                         f"the collecting thread (generation {pause[1]})")
            self.emit(
                "⏱️  STALL: " + "; ".join(why)
                + f"\nexecutor: {shown}"
                + f"\nprocess CPU: {cpu:.1f}s in the {wall:.1f}s before this report; "
                  f"longest garbage collection in that time: {collected}\n"
                + format_all_stacks(self.main_ident)
            )


def start_from_env(loop) -> Optional[StallWatchdog]:
    """Start the watchdog when ``ZIYA_STALL_DUMP`` names a threshold."""
    import os
    raw = (os.environ.get("ZIYA_STALL_DUMP") or "").strip()
    if not raw:
        return None
    try:
        threshold = float(raw)
    except ValueError:
        logger.warning(f"ZIYA_STALL_DUMP={raw!r} is not a number; watchdog disabled")
        return None
    if threshold <= 0:
        return None
    wd = StallWatchdog(loop, threshold).start()
    logger.info(f"⏱️  stall watchdog armed: dumps all thread stacks when the loop or "
                f"the to_thread executor is stuck for {threshold:.0f}s; reports are "
                f"appended to {stall_log_path()}")
    return wd
