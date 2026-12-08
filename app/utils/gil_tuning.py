"""GIL switch interval for the server process.

A thread that releases the GIL for a system call has to win it back before
it can continue.  When another Python thread is CPU-bound, that thread gives
the GIL up only once per switch interval (CPython's default is 5 ms), so
every file call and every wake-up of the event-loop thread costs up to one
interval.  Code on the loop that makes hundreds of file calls (a chat-record
read-modify-write, a bead save) then takes seconds while using almost no
CPU, and every stream and request waits with it.

Measured on the 2026-12-04 stall hunt: 150 ``os.stat`` calls beside one
CPU-bound thread took 813 ms at 5 ms and 105 ms at 0.5 ms; beside four,
3,172 ms and 315 ms.  With no CPU-bound thread the two settings cost the
same.  See tests/test_gil_switch_interval.py.
"""
from __future__ import annotations

import sys

SERVER_SWITCH_INTERVAL_S = 0.0005


def tighten_switch_interval(interval: float = SERVER_SWITCH_INTERVAL_S) -> float:
    """Lower the interpreter's switch interval to ``interval`` when it is
    larger.  Returns the interval that was in force before the call.  An
    interval already at or below ``interval`` is left alone."""
    previous = sys.getswitchinterval()
    if previous > interval:
        sys.setswitchinterval(interval)
    return previous
