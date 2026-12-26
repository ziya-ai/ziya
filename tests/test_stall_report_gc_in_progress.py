"""A stall report names a garbage collection that is still running.

Stall reports of 2026-12-21 (reports 14 to 26 of one log): twelve times one
thread held the GIL for 12 to 38 s and nothing else ran, the watchdog
included.  One report named a generation-2 collection of 19,394 ms.  The
other eleven said "longest garbage collection in that time: 20 ms": a
collection was recorded only when it ended, and those reports were written
while it was still running (the watchdog gets the GIL when a finalizer
inside the collection gives it up).  Six of them showed the busy thread
inside a finalizer or a weakref callback.

What must hold:
  - a collection that has started and not ended is visible, with its
    generation and thread;
  - a report written during it says so and marks the collecting thread's
    stack;
  - a collection that took at least the threshold gets an entry of its own
    when it ends, with its real length, whether or not a stall was reported;
  - a short collection adds nothing.

The collections here are real: a cycle whose finalizer sleeps, which is how
a collection gives up the GIL on the server.  A "short" collection is one of
the youngest generation: how long a full one takes depends on the heap of
the process running the tests (0.10 s after 340 other tests), so nothing
here assumes a full collection is quick.
"""
import asyncio
import gc
import re
import threading
import time

import pytest

from app.utils import gc_bulk_load
from app.utils import stall_watchdog as sw


class _Cycle:
    """Garbage only a collection frees; ``on_del`` runs inside it."""

    def __init__(self, on_del):
        self.me = self
        self.on_del = on_del

    def __del__(self):
        self.on_del()


def _collect_with(on_del):
    """One full collection that runs ``on_del`` in a finalizer."""
    was = gc.isenabled()
    gc.disable()                      # so no young collection frees it first
    try:
        _Cycle(on_del)
        gc.collect()
    finally:
        if was:
            gc.enable()


@pytest.fixture
def pauses():
    g = sw.GcPauses()
    gc.callbacks.append(g)
    yield g
    gc.callbacks.remove(g)


# ── GcPauses ────────────────────────────────────────────────────────────

def test_a_running_collection_is_visible_from_inside_it(pauses):
    seen = []
    _collect_with(lambda: (time.sleep(0.1), seen.append(pauses.in_progress())))
    assert len(seen) == 1                                   # the finalizer ran
    secs, generation, ident = seen[0]
    assert generation == 2 and ident == threading.get_ident() and secs >= 0.1
    assert pauses.in_progress() is None                     # and it ended


def test_nothing_is_in_progress_when_no_collection_runs(pauses):
    assert pauses.in_progress() is None
    gc.collect()
    assert pauses.in_progress() is None


def test_full_collections_are_counted_apart_from_the_young_ones(pauses):
    _collect_with(lambda: time.sleep(0.1))
    assert pauses.full_count == 1 and pauses.last_full[1] >= 0.1
    longest = pauses.longest_full
    for _ in range(300):                                    # more than the recent list holds
        gc.collect(0)
    assert pauses.longest_since(0)[1] == 0                  # control: the full one was pushed out
    assert pauses.full_count == 1 and pauses.longest_full == longest
    gc.collect()
    assert pauses.full_count == 2 and pauses.longest_full == longest


def test_only_long_collections_are_queued_and_each_once():
    g = sw.GcPauses(note_floor_s=0.1)
    gc.callbacks.append(g)
    try:
        gc.collect(0)                                       # short, whatever the heap
        assert g.take_long() == []
        _collect_with(lambda: time.sleep(0.15))
    finally:
        gc.callbacks.remove(g)
    (ended_at, secs, generation, cpu, ident), = g.take_long()
    assert secs >= 0.15 and generation == 2 and cpu < secs and ident == threading.get_ident()
    assert g.take_long() == []
    quiet = sw.GcPauses()                                   # no floor: nothing queued
    quiet("start", {"generation": 2})
    time.sleep(0.12)
    quiet("stop", {"generation": 2})
    assert quiet.take_long() == [] and quiet.full_count == 1


# ── the collector line ──────────────────────────────────────────────────

def test_the_collector_line_before_and_after_a_full_collection(pauses):
    line = sw.describe_collector(pauses)
    assert line.startswith("no full collection since the watchdog started")
    assert f"thresholds {tuple(gc.get_threshold())}" in line
    assert re.search(r"counts \(\d+, \d+, \d+\)", line)
    assert re.search(r"[\d.]+M allocated blocks", line)
    assert "held off" not in line
    _collect_with(lambda: time.sleep(0.1))
    line = sw.describe_collector(pauses)
    m = re.match(r"1 full collection since the watchdog started \(([\d.]+)s in total\), "
                 r"the longest ([\d.]+)s, the last \d+s ago \(([\d.]+)s, freed ([\d,]+) objects\); "
                 r"([\d,]+) objects freed by all of them; ", line)
    assert m, line
    assert m.group(1) == m.group(2) == m.group(3) and float(m.group(1)) >= 0.1
    assert m.group(4) == m.group(5)                         # one collection: the last is all


def test_the_collector_line_says_when_full_collections_are_held_off(pauses):
    with gc_bulk_load.bulk_load():
        assert "(full collections held off by a bulk load)" in sw.describe_collector(pauses)
    assert "held off" not in sw.describe_collector(pauses)


# ── the report ──────────────────────────────────────────────────────────

def _reports(block, settle=0.5):
    """What the watchdog emits when the loop thread runs ``block()``."""
    async def main():
        loop = asyncio.get_running_loop()
        reports = []
        wd = sw.StallWatchdog(loop, threshold_s=0.2, emit=reports.append,
                              ping_interval_s=0.05, main_ident=threading.get_ident()).start()
        try:
            await asyncio.sleep(0.2)
            block()
            await asyncio.sleep(settle)
        finally:
            wd.stop()
        return reports

    return asyncio.run(main())


def test_a_report_written_during_a_collection_names_it():
    reports = _reports(lambda: _collect_with(lambda: time.sleep(0.9)))
    stall = [r for r in reports if "STALL:" in r]
    assert len(stall) == 1, reports
    text = stall[0]
    # Written before the collection ended: it is not among the finished ones.
    assert "longest garbage collection in that time: none" in text
    m = re.search(r"\ngarbage collection running: generation 2, for ([\d.]+)s so far, "
                  r"in thread (\S+) 0x[0-9a-f]+\n", text)
    assert m, text[:600]
    assert float(m.group(1)) >= 0.15
    assert m.group(2) == threading.current_thread().name
    # Its stack is marked, and is the one inside the finalizer.
    header = re.search(r"--- thread \S+ 0x[0-9a-f]+ \(event loop\) "
                       r"\(collecting garbage, generation 2\)\n", text)
    assert header, text[:900]
    assert "__del__" in text[header.end():].split("--- thread", 1)[0]
    assert text.index("garbage collection running:") < text.index("--- thread")


def test_the_report_carries_the_collector_line():
    reports = _reports(lambda: time.sleep(0.8))
    text, = reports
    assert re.search(r"\ncollector: (no|\d+) full collection.*allocated blocks\n", text), text[:600]
    assert text.index("collector:") < text.index("--- thread")


def test_a_stall_with_no_collection_says_nothing_of_one():
    """Control for the test above it: the line is not always there."""
    reports = _reports(lambda: time.sleep(0.8))
    assert len(reports) == 1 and "STALL:" in reports[0]
    assert "garbage collection running" not in reports[0]
    assert "collecting garbage" not in reports[0]


def test_the_collection_gets_its_own_entry_when_it_ends():
    reports = _reports(lambda: _collect_with(lambda: time.sleep(0.9)))
    notes = [r for r in reports if r.startswith("⏱️  GC:")]
    assert len(notes) == 1, reports
    m = re.match(r"⏱️  GC: a generation 2 collection took ([\d.]+)s \(([\d.]+)s of it CPU in "
                 r"the collecting thread, (\S+) 0x[0-9a-f]+\) and ended \d+s ago\.", notes[0])
    assert m, notes[0]
    # It slept for most of it: wall time is not the collector's CPU time.
    assert float(m.group(1)) >= 0.9 and float(m.group(1)) - float(m.group(2)) >= 0.8
    assert m.group(3) == threading.current_thread().name
    assert "\ncollector: 1 full collection" in notes[0]
    assert "--- thread" not in notes[0]                             # no stacks: it is over
    # After the stall report, which was written while it ran.
    assert reports.index(notes[0]) > [i for i, r in enumerate(reports) if "STALL:" in r][0]


def test_a_long_collection_on_another_thread_is_noted_without_a_stall():
    """The finalizer sleeps, so the loop keeps running: no stall, one entry."""
    def block():
        t = threading.Thread(target=lambda: _collect_with(lambda: time.sleep(0.4)),
                             name="collector-under-test")
        t.start()
        return t

    async def main():
        loop = asyncio.get_running_loop()
        reports = []
        wd = sw.StallWatchdog(loop, threshold_s=0.2, emit=reports.append,
                              ping_interval_s=0.05, main_ident=threading.get_ident()).start()
        try:
            t = block()
            while t.is_alive():
                await asyncio.sleep(0.02)
            await asyncio.sleep(0.3)
        finally:
            wd.stop()
        t.join()
        return reports

    reports = asyncio.run(main())
    # While the finalizer slept the loop ran, so the sleep caused no stall.
    # (The marking before it holds the GIL; in a very large test process
    # that alone can pass the threshold, so a stall report is not ruled out.)
    notes = [r for r in reports if r.startswith("⏱️  GC:")]
    assert len(notes) == 1, reports
    m = re.match(r"⏱️  GC: a generation 2 collection took ([\d.]+)s ", notes[0])
    assert m and float(m.group(1)) >= 0.4
    # The thread has ended by the time the entry is written.
    assert "a thread that has ended" in notes[0] or "collector-under-test" in notes[0]


def test_short_collections_add_no_entry():
    reports = _reports(lambda: [gc.collect(0) for _ in range(50)], settle=0.4)
    assert reports == []
