"""
A deadline on process exit once the server has finished.

Ctrl-C stops uvicorn, the lifespan shutdown runs, and "Finished server
process" is logged.  The process then still has two waits ahead of it, and
neither has a useful bound:

  * ``asyncio.run`` cancels the tasks that are left and waits for each to
    finish.  A task that holds on through cancellation (the Bedrock stream
    cleanup waits for a blocking ``close()``) keeps it waiting.
  * the interpreter joins every non-daemon thread, which includes every
    ``ThreadPoolExecutor`` worker.  A worker inside a blocking socket read
    (a model stream, a request still waiting for its first byte) cannot be
    interrupted from Python, and botocore's read timeout is 300 s.

Reported 2026-12-05: Ctrl-C with two turns streaming left the terminal
hung in ``concurrent.futures.thread._python_exit`` until two more Ctrl-C.

By the time the server has finished there is nobody left to deliver a
worker's result to, so waiting for it only delays the exit.  ``arm`` starts
a daemon thread that sleeps for a grace period.  A process that exits in
that time never hears from it.  One that is still alive is exited: the
threads it was waiting on are logged, exit handlers run, then ``os._exit``.
"""
from __future__ import annotations

import atexit
import os
import sys
import threading
import time
from typing import Any, Callable, List, Optional

from app.utils.logging_utils import logger

# Seconds allowed between the server finishing and the process being gone.
# A normal exit takes well under one.
EXIT_GRACE_SECONDS = 5.0
# Seconds allowed for exit handlers (log drain, token-calibration flush)
# before the process is ended without them.
CLEANUP_SECONDS = 3.0

_watcher: Optional[threading.Thread] = None
_arm_lock = threading.Lock()


def _where(frame: Any, depth: int = 6) -> str:
    """Innermost frames of a thread, e.g. ``ssl.py:1104 read < ...``."""
    parts: List[str] = []
    while frame is not None and len(parts) < depth:
        code = frame.f_code
        parts.append(f"{os.path.basename(code.co_filename)}:{frame.f_lineno} {code.co_name}")
        frame = frame.f_back
    return " < ".join(parts)


_POOL_SOURCE = os.path.join("concurrent", "futures", "thread.py")


def _idle_pool_worker(frame: Any) -> bool:
    """An executor worker waiting for work.  Its innermost Python frame is
    the pool's own loop (the queue read below it is C); it ends as soon as
    the interpreter tells the pool to stop, so the exit is not waiting on it."""
    code = frame.f_code
    return code.co_name == "_worker" and code.co_filename.endswith(_POOL_SOURCE)


def waiting_on() -> List[str]:
    """What the exit is waiting for: the main thread's position, then each
    live non-daemon thread that is doing something."""
    frames = sys._current_frames()
    me = threading.current_thread()
    main = threading.main_thread()
    out: List[str] = []
    if main is not me and main.ident in frames:
        out.append(f"main thread at {_where(frames[main.ident])}")
    for t in threading.enumerate():
        if t is me or t is main or t.daemon or not t.is_alive():
            continue
        frame = frames.get(t.ident)
        if frame is None or _idle_pool_worker(frame):
            continue
        out.append(f"{t.name} at {_where(frame)}")
    return out


def _run_exit_handlers() -> None:
    try:
        atexit._run_exitfuncs()
    except Exception:  # noqa: BLE001 -- nothing may stop the exit
        pass
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.flush()
        except Exception:  # noqa: BLE001
            pass


def arm(exit_code: Callable[[], int] = lambda: 0, *,
        grace: float = EXIT_GRACE_SECONDS,
        before_exit: Optional[Callable[[], None]] = None,
        cleanup: Callable[[], None] = _run_exit_handlers,
        exit_fn: Callable[[int], None] = os._exit,
        reason: str = "after the server finished") -> threading.Thread:
    """Exit the process if it is still running ``grace`` seconds from now.

    ``exit_code`` is read when the deadline passes.  ``before_exit`` runs
    first (the pending-restart exec, which replaces the process and so never
    returns when a restart was begun).  Arming twice keeps the first deadline.
    """
    global _watcher
    with _arm_lock:
        if _watcher is not None:
            return _watcher

        def watch() -> None:
            time.sleep(grace)
            try:
                code = int(exit_code())
            except Exception:  # noqa: BLE001
                code = 1
            try:
                held = waiting_on()
                logger.warning(
                    "Exit was still waiting %gs %s; exiting now. "
                    "Waiting on: %s", grace, reason, "; ".join(held) or "nothing identifiable")
            except Exception:  # noqa: BLE001 -- the report is optional, the exit is not
                pass
            # Exit handlers get CLEANUP_SECONDS; one that blocks does not
            # bring the hang back.
            hard = threading.Timer(CLEANUP_SECONDS, exit_fn, args=(code,))
            hard.daemon = True
            hard.start()
            try:
                if before_exit is not None:
                    before_exit()
                cleanup()
            except Exception:  # noqa: BLE001
                pass
            hard.cancel()
            exit_fn(code)

        _watcher = threading.Thread(target=watch, name="ziya-exit-deadline", daemon=True)
        _watcher.start()
        return _watcher


def arm_after_serve(server: Any, exit_code: Callable[[], int] = lambda: 0, *,
                    on_return: Optional[Callable[[], None]] = None, **kwargs: Any) -> None:
    """Arm the deadline when ``server.serve()`` (uvicorn) returns.

    That is the moment "Finished server process" is logged, and it is
    before ``asyncio.run`` starts waiting for leftover tasks, so a wait
    there is covered as well as the thread join at interpreter exit.

    ``on_return`` is then called once, on the event loop's thread, while
    the tasks that are left have not yet been cancelled.  It is the one
    place every stop passes: a second Ctrl-C makes uvicorn skip the
    lifespan shutdown.  It must not await or block for long; an exception
    from it is dropped.
    """
    serve = server.serve

    async def serve_then_arm(*args: Any, **kw: Any) -> Any:
        try:
            return await serve(*args, **kw)
        finally:
            arm(exit_code, **kwargs)
            if on_return is not None:
                try:
                    on_return()
                except Exception:  # noqa: BLE001 -- nothing may stop the exit
                    pass

    server.serve = serve_then_arm


def _reset_for_tests() -> None:
    global _watcher
    _watcher = None
