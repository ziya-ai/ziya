"""Pacing for background scans that parse large JSON on a worker thread.

``json.loads`` holds the GIL from the start of a parse to its end.  A worker
thread parsing large records one after another therefore keeps the event
loop's thread waiting: the loop thread gets the GIL back for one switch
interval (5 ms) per parse, so a few milliseconds of loop work take seconds.
Stall report of 2026-12-06: the startup summary warm-up was parsing every
chat (1,689 files, 459 MB, up to 24 MB each) while 13 MCP connects were
ready on the loop, and the loop ran no callback for 4 s.  Its thread was
shown entering logging's after-fork hook, which is where it waited for the
GIL, not where the time went.

A thread inside ``paced()`` sleeps after each parse that took at least
MIN_PARSE_S, for as long as the parse took (at most MAX_PAUSE_S), which
gives the GIL to the loop for that time.  Measured with a 24 MB record
parsed repeatedly: 5 x 13 connect-like steps took 3,210 ms unpaced, 943 ms
paced (about 470 ms with no parser), and the scan ran at half its rate.

Only threads that do background work enter ``paced()``.  A read made while
serving a request is never paced: someone is waiting for it.
"""
from __future__ import annotations

import json
import threading
import time
from contextlib import contextmanager
from typing import Any, Iterator

# A parse shorter than one switch interval does not keep the loop waiting.
MIN_PARSE_S = 0.005
# Longest pause per record, so a very large record does not stall the scan.
MAX_PAUSE_S = 0.05

_local = threading.local()
_sleep = time.sleep


@contextmanager
def paced() -> Iterator[None]:
    """Pace every ``loads`` this thread makes inside the block."""
    before = getattr(_local, "on", False)
    _local.on = True
    _local.mark = time.perf_counter()
    try:
        yield
    finally:
        _local.on = before


def is_paced() -> bool:
    return getattr(_local, "on", False)


def checkpoint() -> None:
    """A point between two units of Python work (a file indexed, a cache
    entry written).  On a paced thread that has worked at least MIN_PARSE_S
    since its last pause, sleep for that long (at most MAX_PAUSE_S).
    Elsewhere, nothing."""
    if not getattr(_local, "on", False):
        return
    now = time.perf_counter()
    worked = now - getattr(_local, "mark", now)
    if worked >= MIN_PARSE_S:
        _sleep(min(worked, MAX_PAUSE_S))
        _local.mark = time.perf_counter()


def loads(raw: Any) -> Any:
    """``json.loads``, followed by a pause on a paced thread."""
    if not getattr(_local, "on", False):
        return json.loads(raw)
    started = time.perf_counter()
    try:
        return json.loads(raw)
    finally:
        took = time.perf_counter() - started
        if took >= MIN_PARSE_S:
            _sleep(min(took, MAX_PAUSE_S))
            _local.mark = time.perf_counter()
