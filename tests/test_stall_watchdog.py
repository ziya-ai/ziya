"""The stall watchdog (app/utils/stall_watchdog.py) reports the two stall
shapes seen on the live server and stays quiet otherwise.

  1. Loop parked: a coroutine blocks the event loop synchronously.  The
     report names the loop as the trigger and its stack shows the blocker.
  2. Executor saturated: every default-executor worker is busy and work is
     queued, while the loop itself stays responsive.  Only the census can
     show this -- a stack dump alone reads as "everything is idle".

Each is also paired with its negative (no report when the condition does
not hold), and one report per episode is pinned.
"""
import asyncio
import concurrent.futures
import threading
import time

import pytest

from app.utils import stall_watchdog as sw


def _collect():
    reports = []
    return reports, reports.append


@pytest.mark.asyncio
async def test_reports_parked_event_loop_with_its_stack():
    loop = asyncio.get_running_loop()
    reports, emit = _collect()
    wd = sw.StallWatchdog(loop, threshold_s=0.2, emit=emit, ping_interval_s=0.05,
                          main_ident=threading.get_ident()).start()
    try:
        await asyncio.sleep(0.3)           # responsive: nothing reported
        assert reports == []

        def _block_loop_inline():
            time.sleep(0.8)                # the defect: sync work on the loop

        _block_loop_inline()
        await asyncio.sleep(0.3)
    finally:
        wd.stop()
    assert len(reports) == 1, reports      # one report for one episode
    text = reports[0]
    assert "event loop did not run a callback" in text
    assert "(event loop)" in text
    assert "_block_loop_inline" in text    # the stack names the blocker


@pytest.mark.asyncio
async def test_reports_saturated_default_executor_while_loop_is_fine():
    loop = asyncio.get_running_loop()
    ex = concurrent.futures.ThreadPoolExecutor(max_workers=2)
    loop.set_default_executor(ex)
    reports, emit = _collect()
    wd = sw.StallWatchdog(loop, threshold_s=0.2, emit=emit, ping_interval_s=0.05).start()
    release = threading.Event()
    try:
        # Fill both workers and queue a third item; the loop keeps running.
        futs = [asyncio.ensure_future(asyncio.to_thread(release.wait, 5)) for _ in range(3)]
        await asyncio.sleep(0.6)
        assert len(reports) == 1, reports
        assert "default executor saturated" in reports[0]
        assert "2/2 workers busy, 1 queued" in reports[0]
        assert "event loop did not run" not in reports[0]
    finally:
        release.set()
        await asyncio.gather(*futs)
        wd.stop()
        ex.shutdown(wait=True)


def test_executor_census_before_any_to_thread():
    loop = asyncio.new_event_loop()
    try:
        assert sw.executor_census(loop)["created"] == 0
    finally:
        loop.close()


def test_start_from_env(monkeypatch):
    loop = asyncio.new_event_loop()
    try:
        monkeypatch.delenv("ZIYA_STALL_DUMP", raising=False)
        assert sw.start_from_env(loop) is None
        monkeypatch.setenv("ZIYA_STALL_DUMP", "nope")
        assert sw.start_from_env(loop) is None
        monkeypatch.setenv("ZIYA_STALL_DUMP", "5")
        wd = sw.start_from_env(loop)
        assert wd is not None and wd.threshold == 5.0
        wd.stop()
    finally:
        loop.close()


# ── uvloop: the loop the server actually runs on ─────────────────────────
#
# uvloop.Loop keeps its default executor in a C attribute, so
# ``executor_census`` reads nothing ('created': 0 in every production dump)
# and the census-based check can never fire.  2026-11-20: with ~16
# conversations running, tool calls and saves queued behind a full
# default executor while the loop answered every ping, and no report was
# written.  The watchdog must find that by running a job on the executor.

def _run_on_uvloop(coro_fn):
    uvloop = pytest.importorskip("uvloop")
    return uvloop.run(coro_fn())


def test_uvloop_hides_its_default_executor_from_the_census():
    """The premise.  If uvloop ever exposes the executor, the probe is no
    longer the only signal and this file should be revisited."""
    async def main():
        loop = asyncio.get_running_loop()
        await asyncio.to_thread(lambda: None)
        return sw.executor_census(loop)

    assert _run_on_uvloop(main)["max_workers"] is None


def test_reports_saturated_default_executor_on_uvloop():
    async def main():
        loop = asyncio.get_running_loop()
        ex = concurrent.futures.ThreadPoolExecutor(
            max_workers=2, thread_name_prefix="probe-pool")
        loop.set_default_executor(ex)
        reports, emit = _collect()
        wd = sw.StallWatchdog(loop, threshold_s=0.2, emit=emit,
                              ping_interval_s=0.05).start()
        release = threading.Event()

        def _parked_worker():
            release.wait(5)

        try:
            await asyncio.sleep(0.4)       # idle executor: nothing reported
            assert reports == []
            futs = [asyncio.ensure_future(asyncio.to_thread(_parked_worker))
                    for _ in range(2)]
            await asyncio.sleep(0.8)       # loop stays responsive throughout
            first = list(reports)
        finally:
            release.set()
            await asyncio.gather(*futs)
        await asyncio.sleep(0.4)           # recovered: episode ends
        release.clear()
        futs = [asyncio.ensure_future(asyncio.to_thread(_parked_worker))
                for _ in range(2)]
        try:
            await asyncio.sleep(0.8)       # a second episode is reported too
        finally:
            release.set()
            await asyncio.gather(*futs)
            wd.stop()
            ex.shutdown(wait=True)
        return first, reports

    first, reports = _run_on_uvloop(main)
    assert len(first) == 1, first          # one report for one episode
    text = first[0]
    assert "default executor did not start a job" in text
    assert "event loop did not run" not in text
    assert "_parked_worker" in text        # the stacks name what holds the workers
    assert len(reports) == 2, reports


def test_a_parked_loop_is_not_reported_as_a_full_executor_on_uvloop():
    """The probe is submitted by the loop; while the loop is parked it has
    not been submitted, and its wait must not count."""
    async def main():
        loop = asyncio.get_running_loop()
        reports, emit = _collect()
        wd = sw.StallWatchdog(loop, threshold_s=0.2, emit=emit,
                              ping_interval_s=0.05,
                              main_ident=threading.get_ident()).start()
        try:
            await asyncio.sleep(0.2)
            time.sleep(0.8)
            await asyncio.sleep(0.4)
        finally:
            wd.stop()
        return reports

    reports = _run_on_uvloop(main)
    assert len(reports) == 1, reports
    assert "event loop did not run a callback" in reports[0]
    assert "default executor" not in reports[0].split("\n", 1)[0]


# ── what the process was doing while the loop did not answer ─────────────
# Stall report 2026-12-06: the loop thread had no Python frame, so the
# stacks could not say whether it was waiting for the GIL or blocked
# outside Python.

def _stalled_report(block):
    """The report for a loop parked by ``block()`` for about 0.8 s."""
    import re

    async def main():
        loop = asyncio.get_running_loop()
        reports, emit = _collect()
        wd = sw.StallWatchdog(loop, threshold_s=0.2, emit=emit, ping_interval_s=0.05,
                              main_ident=threading.get_ident()).start()
        try:
            await asyncio.sleep(0.2)
            block()
            await asyncio.sleep(0.4)
        finally:
            wd.stop()
        return reports

    # Stall reports only: a collection that outlasts the threshold also gets
    # a "GC:" entry of its own when it ends, and how long a full collection
    # takes depends on the heap of the process running the tests.
    reports = [r for r in asyncio.run(main()) if "STALL:" in r]
    assert len(reports) == 1, reports
    m = re.search(r"\nprocess CPU: ([\d.]+)s in the ([\d.]+)s before this report; "
                  r"longest garbage collection in that time: (.+)\n", reports[0])
    assert m, reports[0][:400]
    assert reports[0].index("process CPU:") < reports[0].index("--- thread")
    return float(m.group(1)), float(m.group(2)), m.group(3)


def test_the_report_tells_an_idle_stall_from_a_cpu_bound_one():
    def spin():
        end = time.monotonic() + 0.8
        while time.monotonic() < end:
            sum(range(2000))

    idle_cpu, idle_wall, _ = _stalled_report(lambda: time.sleep(0.8))
    busy_cpu, busy_wall, _ = _stalled_report(spin)
    assert idle_wall >= 0.2 and busy_wall >= 0.2
    assert idle_cpu <= 0.1                          # blocked outside Python
    assert busy_cpu >= 0.5 * busy_wall              # Python held the GIL


def test_the_report_names_a_garbage_collection_in_the_window():
    import gc
    _, _, quiet = _stalled_report(lambda: time.sleep(0.8))
    assert quiet == "none"                          # control: none ran
    # At the start of the stall: the report is written once the threshold
    # passes, so a collection after that belongs to no report.
    _, _, collected = _stalled_report(lambda: (gc.collect(), time.sleep(0.8)))
    assert collected.endswith("(generation 2)") and " ms " in collected
    # The callback is removed when the watchdog stops.
    assert not any(isinstance(cb, sw.GcPauses) for cb in gc.callbacks)
