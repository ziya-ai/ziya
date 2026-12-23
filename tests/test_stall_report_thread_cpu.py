"""A stall report names the threads that used the CPU.

The report's stacks are one sample taken after the stall.  In about fifteen
of 119 reports from one machine (December 2026) the process had used 20 or
more CPU-seconds in the window while the sample showed the event loop idle
or in a cheap call and no thread in CPU-bound code, so the report could not
say what starved the loop.
"""
import asyncio
import sys
import threading
import time

import pytest

from app.utils import stall_watchdog as sw
from app.utils import thread_cpu as tc

supported = pytest.mark.skipif(
    not (sys.platform == "darwin" or sys.platform.startswith("linux")),
    reason="per-thread CPU is read on macOS and Linux")


def _burn(seconds, stop=None):
    end = time.monotonic() + seconds
    while time.monotonic() < end and not (stop and stop.is_set()):
        sum(range(5000))


@supported
def test_readings_are_keyed_by_native_id_and_move_only_for_the_busy_thread():
    idle_stop = threading.Event()
    idle = threading.Thread(target=idle_stop.wait, args=(10,), name="idle")
    busy = threading.Thread(target=_burn, args=(0.5,), name="busy")
    idle.start()
    before = tc.thread_cpu_times()
    busy.start()
    time.sleep(0.3)
    after = tc.thread_cpu_times()
    names = {t.native_id: t.name for t in threading.enumerate()}
    busy.join()
    idle_stop.set()
    idle.join()
    assert threading.main_thread().native_id in before and idle.native_id in before
    assert after[busy.native_id] > 0.1                       # most of 0.3 s, GIL permitting
    assert after[idle.native_id] - before[idle.native_id] < 0.05
    line = tc.busiest(before, after, names)
    assert line.startswith("busy ") and "idle" not in line


@supported
def test_a_reading_survives_threads_starting_and_ending_under_it():
    stop = threading.Event()

    def churn():
        while not stop.is_set():
            ts = [threading.Thread(target=lambda: None) for _ in range(20)]
            for t in ts:
                t.start()
            for t in ts:
                t.join()

    c = threading.Thread(target=churn)
    c.start()
    try:
        for _ in range(300):
            assert threading.main_thread().native_id in tc.thread_cpu_times()
    finally:
        stop.set()
        c.join()


def test_busiest_ranks_caps_and_says_nothing_without_two_readings():
    before = {1: 1.0, 2: 0.0, 3: 5.0}
    after = {1: 4.0, 2: 0.01, 3: 5.5, 4: 2.0}                # 4 started in the window
    assert tc.busiest(before, after, {1: "a", 3: "c"}) == "a 3.0s, (native thread 4) 2.0s, c 0.5s"
    assert tc.busiest(before, after, {1: "a", 3: "c"}, top=1) == "a 3.0s; 3 other threads 2.5s"
    assert tc.busiest({}, after, {}) == "" and tc.busiest(before, {}, {}) == ""
    assert tc.busiest(before, before, {}) == ""              # nobody used any


def test_an_unreadable_platform_is_an_empty_reading(monkeypatch):
    def boom():
        raise OSError("no")
    monkeypatch.setattr(tc, "_darwin", boom)
    monkeypatch.setattr(tc, "_linux", boom)
    assert tc.thread_cpu_times() == {}


@supported
def test_the_stall_report_names_the_thread_that_starved_the_loop():
    """The seam: the watchdog's own report, from a loop blocked while another
    thread burns CPU."""
    reports = []

    async def main():
        loop = asyncio.get_running_loop()
        wd = sw.StallWatchdog(loop, threshold_s=0.3, emit=reports.append,
                              ping_interval_s=0.05).start()
        await asyncio.sleep(0.2)                             # a baseline reading exists
        stop = threading.Event()
        hog = threading.Thread(target=_burn, args=(5, stop), name="cpu-hog")
        hog.start()
        try:
            time.sleep(1.0)                                  # the loop is blocked; the hog runs
        finally:
            stop.set()
            hog.join()
        await asyncio.sleep(0.2)
        wd.stop()

    asyncio.run(main())
    assert reports, "no stall was reported"
    line = next(l for l in reports[0].splitlines() if l.startswith("thread CPU in that time: "))
    assert "cpu-hog " in line
    assert reports[0].index("process CPU:") < reports[0].index(line) < reports[0].index("--- thread")
