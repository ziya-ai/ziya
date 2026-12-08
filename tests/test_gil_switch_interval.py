"""The server lowers the GIL switch interval at startup.

With CPython's default 5 ms interval, a thread that releases the GIL for a
system call waits up to 5 ms to get it back whenever another Python thread is
CPU-bound.  Storage code on the event loop makes hundreds of such calls, so
it took seconds while using no CPU (stall hunt of 2026-12-04: ``bead_create``
34 ms idle, 2.7 s beside one CPU-bound thread).

Seams asserted:
  * the lifespan in app/server.py calls ``tighten_switch_interval``;
  * the call lowers the interval and never raises one already lower;
  * the effect it exists for: file calls beside a CPU-bound thread finish
    several times sooner at the server's interval than at the default.
"""
import ast
import os
import sys
import threading
import time
from pathlib import Path

import pytest

from app.utils import gil_tuning

_SERVER = Path(__file__).resolve().parent.parent / "app" / "server.py"


@pytest.fixture
def restore_interval():
    before = sys.getswitchinterval()
    yield before
    sys.setswitchinterval(before)


def test_lowers_the_default_interval_and_reports_the_previous_one(restore_interval):
    sys.setswitchinterval(0.005)
    previous = gil_tuning.tighten_switch_interval()
    assert previous == pytest.approx(0.005)
    assert sys.getswitchinterval() == pytest.approx(gil_tuning.SERVER_SWITCH_INTERVAL_S)
    assert gil_tuning.SERVER_SWITCH_INTERVAL_S < 0.005


def test_an_interval_already_lower_is_left_alone(restore_interval):
    sys.setswitchinterval(0.0001)
    assert gil_tuning.tighten_switch_interval() == pytest.approx(0.0001)
    assert sys.getswitchinterval() == pytest.approx(0.0001)


def test_server_lifespan_calls_it():
    tree = ast.parse(_SERVER.read_text(encoding="utf-8"))
    lifespan = next(n for n in ast.walk(tree)
                    if isinstance(n, ast.AsyncFunctionDef) and n.name == "lifespan")
    called = {n.func.id for n in ast.walk(lifespan)
              if isinstance(n, ast.Call) and isinstance(n.func, ast.Name)}
    assert "tighten_switch_interval" in called


def _file_calls_beside_a_busy_thread(interval: float, calls: int = 60) -> float:
    sys.setswitchinterval(interval)
    stop = threading.Event()

    def spin():
        x = 0
        while not stop.is_set():
            for _ in range(20000):
                x += 1

    worker = threading.Thread(target=spin, daemon=True)
    worker.start()
    try:
        time.sleep(0.1)
        t0 = time.perf_counter()
        for _ in range(calls):
            os.stat(__file__)
        return time.perf_counter() - t0
    finally:
        stop.set()
        worker.join()


def test_file_calls_beside_a_cpu_bound_thread_are_several_times_faster(restore_interval):
    slow = _file_calls_beside_a_busy_thread(0.005)
    fast = _file_calls_beside_a_busy_thread(gil_tuning.SERVER_SWITCH_INTERVAL_S)
    # The convoy is real at the default: each call waits for the busy thread.
    assert slow > 0.1, f"no convoy at the default interval ({slow * 1000:.0f} ms)"
    # Measured 7.8x; 2.5x leaves room for a loaded machine.
    assert slow / fast > 2.5, f"default {slow * 1000:.0f} ms, server interval {fast * 1000:.0f} ms"
