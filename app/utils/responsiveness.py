"""How long work a person is waiting on waits: event-loop lag and the time
jobs spend queued for a worker pool, by work class (app/utils/work_class.py).

The server has one event loop and a few small worker pools shared by every
running turn.  When it is slow there are three places the wait can be: the
browser (design/chat-turn-mux.md), the loop, or a pool's queue.  A stall
report (app/utils/stall_watchdog.py) is one sample after several seconds of
nothing; these are continuous, cheap, and say which of the last two it is
and for whom.

``LoopLag`` is a task on the loop that sleeps ``INTERVAL_S`` and records how
late it woke.  ``timed(pool, cls, fn)`` wraps a job so the time between
submitting it and a worker starting it is recorded under ``pool`` and
``cls``.  ``snapshot()`` is what ``/api/debug/threads`` returns and
``describe()`` the line a stall report carries.  Nothing here raises into
its caller.
"""
from __future__ import annotations

import asyncio
import threading
import time
from collections import deque
from typing import Any, Callable, Deque, Dict, Optional, Tuple, TypeVar

T = TypeVar("T")

INTERVAL_S = 0.25
WINDOW_S = 60.0
KEEP_S = 600.0
_MAX_SAMPLES = 4096

_lock = threading.Lock()
# (pool, class) -> (monotonic time, seconds waited)
_waits: Dict[Tuple[str, str], Deque[Tuple[float, float]]] = {}
_lag: Deque[Tuple[float, float]] = deque(maxlen=int(KEEP_S / INTERVAL_S))
_lag_task: Optional["asyncio.Task[None]"] = None


def record_wait(pool: str, cls: str, seconds: float) -> None:
    with _lock:
        q = _waits.get((pool, cls))
        if q is None:
            q = _waits[(pool, cls)] = deque(maxlen=_MAX_SAMPLES)
        q.append((time.monotonic(), max(0.0, seconds)))


def timed(pool: str, cls: str, fn: Callable[[], T]) -> Callable[[], T]:
    """``fn`` wrapped to record how long it waited for a worker of ``pool``."""
    submitted = time.monotonic()

    def run() -> T:
        record_wait(pool, cls, time.monotonic() - submitted)
        return fn()

    return run


def _summary(samples, since: float) -> Dict[str, Any]:
    vals = sorted(v for t, v in samples if t >= since)
    if not vals:
        return {"n": 0}
    ms = lambda v: round(v * 1000.0, 1)  # noqa: E731
    return {"n": len(vals), "p50_ms": ms(vals[len(vals) // 2]),
            "p95_ms": ms(vals[min(len(vals) - 1, int(len(vals) * 0.95))]),
            "max_ms": ms(vals[-1])}


async def _measure_lag(interval: float) -> None:
    loop = asyncio.get_running_loop()
    while True:
        due = loop.time() + interval
        await asyncio.sleep(interval)
        _lag.append((time.monotonic(), max(0.0, loop.time() - due)))


def start_loop_lag(interval: float = INTERVAL_S) -> bool:
    """Start measuring lag on the running loop.  Idempotent; False when
    there is no running loop."""
    global _lag_task
    if _lag_task is not None and not _lag_task.done():
        return True
    try:
        _lag_task = asyncio.get_running_loop().create_task(
            _measure_lag(interval), name="ziya-loop-lag")
    except RuntimeError:
        return False
    return True


def stop_loop_lag() -> None:
    global _lag_task
    if _lag_task is not None:
        _lag_task.cancel()
    _lag_task = None


def snapshot(window_s: float = WINDOW_S) -> Dict[str, Any]:
    """Loop lag and pool queue waits over the last ``window_s`` seconds."""
    since = time.monotonic() - window_s
    with _lock:
        waits = {k: list(q) for k, q in _waits.items()}
    pools: Dict[str, Dict[str, Any]] = {}
    for (pool, cls), samples in sorted(waits.items()):
        pools.setdefault(pool, {})[cls] = _summary(samples, since)
    return {"window_s": window_s,
            "loop_lag": {"measuring": _lag_task is not None and not _lag_task.done(),
                         **_summary(list(_lag), since)},
            "pool_wait": pools}


def describe(window_s: float = WINDOW_S) -> str:
    """One line for a stall report; '' when nothing was measured."""
    try:
        snap = snapshot(window_s)
    except Exception:  # noqa: BLE001 -- a diagnostic never breaks its caller
        return ""
    parts = []
    lag = snap["loop_lag"]
    if lag.get("n"):
        parts.append(f"loop lag p95 {lag['p95_ms']:.0f} ms, max {lag['max_ms']:.0f} ms")
    for pool, classes in snap["pool_wait"].items():
        for cls, s in classes.items():
            if s.get("n"):
                parts.append(f"{pool}/{cls} queue wait p95 {s['p95_ms']:.0f} ms, "
                             f"max {s['max_ms']:.0f} ms ({s['n']} jobs)")
    return "; ".join(parts)


def reset_for_tests() -> None:
    stop_loop_lag()
    with _lock:
        _waits.clear()
    _lag.clear()
