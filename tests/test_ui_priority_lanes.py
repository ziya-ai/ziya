"""Work a person is waiting on does not queue behind background turns.

Asked for 2026-12-18: with hundreds of threads busy, the UX needs to go
ahead of the batch jobs.  Turns run for hours and many at once, so the
class of a piece of work is decided per operation from what is on screen
now (app/utils/work_class.py), not fixed when a turn starts.

Covered here, end to end where it can be:
  * the class of a turn follows the conversation a tab says it has on
    screen, said over the real mux socket handler;
  * with every background turn worker busy, UI turn work still runs, and
    the wait each class had is recorded;
  * event-loop lag is measured and reaches the stall report.
"""
import asyncio
import os
import sys
import threading
import time

import pytest

sys.path.insert(0, os.path.dirname(__file__))
from test_chat_turn_mux_ws import END, Socket, gen_from, sse  # noqa: E402

import app.agents.chat_turn_mux as mux_mod
import app.agents.chat_turn_relay as relay
from app import context
from app.utils import priority_hold as ph
from app.utils import responsiveness as rs
from app.utils import stall_watchdog as sw
from app.utils import work_class as wc
from app.utils.turn_executor import (TURN_EXECUTOR_WORKERS, run_on_turn_executor,
                                     turn_executor, turn_ui_executor)


@pytest.fixture(autouse=True)
def _clean():
    relay._reset_for_tests()
    mux_mod._reset_for_tests()
    ph._reset_for_tests()
    rs.reset_for_tests()
    yield
    relay._reset_for_tests()
    mux_mod._reset_for_tests()
    ph._reset_for_tests()
    rs.reset_for_tests()


async def _running(conv: str, server_authored: bool) -> asyncio.Event:
    gate = asyncio.Event()
    await relay.start_turn(conv, gen_from([sse({"n": 1}), END], gate, 0),
                           server_authored=server_authored)
    return gate


# ── the class of a piece of work ──────────────────────────────────────────

@pytest.mark.asyncio
async def test_a_request_outside_any_turn_is_ui_and_a_task_is_background():
    assert wc.classify() == wc.UI
    assert wc.classify("no-turn-yet") == wc.UI       # the request that starts a turn
    token = context.set_usage_attribution({"source": "task", "run_id": "r1"})
    try:
        assert wc.classify("no-turn-yet") == wc.BACKGROUND
    finally:
        context.reset_usage_attribution(token)


@pytest.mark.asyncio
async def test_before_any_tab_says_what_is_on_screen_the_starter_decides():
    g1 = await _running("spawned", server_authored=True)
    g2 = await _running("hand-sent", server_authored=False)
    assert not mux_mod.view_known()
    assert wc.classify("spawned") == wc.BACKGROUND
    assert wc.classify("hand-sent") == wc.UI
    g1.set(); g2.set()


@pytest.mark.asyncio
async def test_the_class_follows_the_conversation_on_screen_through_the_socket():
    """Many long-running hand-sent turns: only the one being looked at is
    UI, and it changes the moment the user looks at another."""
    ga = await _running("conv-a", server_authored=False)
    gb = await _running("conv-b", server_authored=False)
    gc = await _running("conv-c", server_authored=True)
    s = await Socket().connect()
    s.send({"op": "view", "conversation_id": "conv-a"})
    await s.until(lambda: mux_mod.view_known())
    assert [wc.classify(c) for c in ("conv-a", "conv-b", "conv-c")] == [
        wc.UI, wc.BACKGROUND, wc.BACKGROUND]
    s.send({"op": "view", "conversation_id": "conv-c"})
    await s.until(lambda: mux_mod.viewed_conversations() == {"conv-c"})
    assert [wc.classify(c) for c in ("conv-a", "conv-b", "conv-c")] == [
        wc.BACKGROUND, wc.BACKGROUND, wc.UI]
    # Looking at a conversation with no turn: nothing running is UI, and the
    # tab has still said so (it is not "unknown").
    s.send({"op": "view", "conversation_id": None})
    await s.until(lambda: mux_mod.viewed_conversations() == set())
    assert mux_mod.view_known() and wc.classify("conv-a") == wc.BACKGROUND
    # The tab going away takes its say with it.
    await s.leave()
    assert not mux_mod.view_known() and wc.classify("conv-a") == wc.UI
    ga.set(); gb.set(); gc.set()


@pytest.mark.asyncio
async def test_a_priority_hold_decides_over_what_is_on_screen():
    ga = await _running("conv-a", server_authored=False)
    gb = await _running("conv-b", server_authored=True)
    s = await Socket().connect()
    s.send({"op": "view", "conversation_id": "conv-a"})
    await s.until(lambda: mux_mod.view_known())
    ph.claim("conv-b")
    assert wc.classify("conv-b") == wc.UI and wc.classify("conv-a") == wc.BACKGROUND
    ph.release()
    assert wc.classify("conv-a") == wc.UI and wc.classify("conv-b") == wc.BACKGROUND
    ph.note_parent("delegate-1", "conv-a")
    assert wc.classify("delegate-1") == wc.BACKGROUND
    await s.leave()
    ga.set(); gb.set()


# ── reserved workers ──────────────────────────────────────────────────────

@pytest.mark.asyncio
async def test_ui_turn_work_runs_while_every_background_worker_is_busy():
    release = threading.Event()
    started = threading.Semaphore(0)

    def block():
        started.release()
        release.wait(10)
        return threading.current_thread().name

    token = wc.set_class(wc.BACKGROUND)
    try:
        busy = [asyncio.ensure_future(run_on_turn_executor(block))
                for _ in range(TURN_EXECUTOR_WORKERS)]
        for _ in busy:
            assert await asyncio.to_thread(started.acquire, True, 5)
        # Positive control: one more background job has no worker.
        queued = asyncio.ensure_future(run_on_turn_executor(lambda: "ran"))
        await asyncio.sleep(0.15)
        assert not queued.done()
    finally:
        wc.reset_class(token)
    try:
        t0 = time.monotonic()
        name = await asyncio.wait_for(
            run_on_turn_executor(lambda: threading.current_thread().name), 2)
        assert name.startswith("ziya-turn-ui") and time.monotonic() - t0 < 1.0
    finally:
        release.set()
    names = await asyncio.gather(*busy)
    assert await queued == "ran"
    assert all(n.startswith("ziya-turn_") for n in names)       # the background pool
    assert turn_executor() is not turn_ui_executor()
    waits = rs.snapshot()["pool_wait"]["turn"]
    assert waits["ui"]["n"] == 1 and waits["ui"]["max_ms"] < 500
    assert waits["background"]["n"] == TURN_EXECUTOR_WORKERS + 1
    assert waits["background"]["max_ms"] >= 100                  # the queued one waited


@pytest.mark.asyncio
async def test_the_class_is_taken_from_the_callers_turn():
    """The seam: no override, the class comes from the conversation in the
    request context and what the tab has on screen."""
    gate = await _running("conv-bg", server_authored=True)
    token = context.set_conversation_id("conv-bg")
    try:
        assert (await run_on_turn_executor(
            lambda: threading.current_thread().name)).startswith("ziya-turn_")
    finally:
        context.reset_conversation_id(token) if hasattr(context, "reset_conversation_id") \
            else context.set_conversation_id(None)
    gate.set()


# ── measurements ──────────────────────────────────────────────────────────

@pytest.mark.asyncio
async def test_loop_lag_is_measured_and_reaches_the_stall_report():
    assert rs.snapshot()["loop_lag"] == {"measuring": False, "n": 0}
    assert rs.start_loop_lag(0.02) and rs.start_loop_lag(0.02)   # idempotent
    await asyncio.sleep(0.1)
    quiet = rs.snapshot()["loop_lag"]
    assert quiet["measuring"] and quiet["n"] >= 2 and quiet["max_ms"] < 150
    reports = []
    wd = sw.StallWatchdog(asyncio.get_running_loop(), threshold_s=0.2, emit=reports.append,
                          ping_interval_s=0.05).start()
    await asyncio.sleep(0.1)
    time.sleep(0.6)                                              # the loop is blocked
    await asyncio.sleep(0.15)
    wd.stop()
    assert rs.snapshot()["loop_lag"]["max_ms"] >= 400
    assert reports, "no stall was reported"
    line = next(l for l in reports[0].splitlines() if l.startswith("waits in the last minute: "))
    assert "loop lag p95" in line
    rs.stop_loop_lag()


def test_the_debug_endpoint_reports_it():
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from app.routes import debug_routes
    rs.record_wait("turn", "ui", 0.004)
    app = FastAPI()
    app.include_router(debug_routes.router)
    body = TestClient(app).get("/api/debug/threads").json()
    assert body["responsiveness"]["pool_wait"]["turn"]["ui"]["n"] == 1
    assert body["view_known"] is False and body["viewed_conversations"] == []
