"""Overflow recovery does not run on the event loop.

Stall report of 2026-12-18: a refused request was recovered by setting 17
tool results aside.  Each is written to the retained-result store under its
file lock, which the periodic sweep held; ``recover`` was called on the event
loop, so the server served nobody while it waited.  ``recover_async`` runs the
same recovery on the store's pool, and the streaming executor must call that.
"""
import asyncio
import pathlib
import re
import threading
import time

import pytest

from app.utils import overflow_resend as orr

EXECUTOR = pathlib.Path(__file__).resolve().parents[1] / "app" / "streaming_tool_executor.py"


@pytest.fixture(autouse=True)
def _clean():
    orr._reset_for_tests()
    orr._recovering.clear()
    yield
    orr._reset_for_tests()
    orr._recovering.clear()


@pytest.mark.asyncio
async def test_recovery_runs_on_the_store_pool_with_the_callers_arguments(monkeypatch):
    seen = {}

    def fake(conversation_id, conversation, iteration, error="", **kwargs):
        seen.update(thread=threading.current_thread().name, cid=conversation_id,
                    conversation=conversation, iteration=iteration, error=error,
                    kwargs=kwargs, in_flight=conversation_id in orr._recovering)
        return {"line": "ok"}

    monkeypatch.setattr(orr, "recover", fake)
    conv = [{"role": "user", "content": "x"}]
    out = await orr.recover_async("c1", conv, 7, "too long", project_root="/p", tools=[1])
    assert out == {"line": "ok"}
    assert seen["thread"].startswith("ziya-results")
    assert seen["thread"] != threading.current_thread().name
    assert (seen["cid"], seen["iteration"], seen["error"]) == ("c1", 7, "too long")
    assert seen["conversation"] is conv            # folded in place, not on a copy
    assert seen["kwargs"] == {"project_root": "/p", "tools": [1]}
    assert seen["in_flight"] and "c1" not in orr._recovering


@pytest.mark.asyncio
async def test_the_loop_keeps_running_while_recovery_waits(monkeypatch):
    release = threading.Event()
    started = threading.Event()

    def blocked(*_a, **_k):
        started.set()
        release.wait(5)            # the store lock, held by a sweep
        return {"line": "done"}

    monkeypatch.setattr(orr, "recover", blocked)
    task = asyncio.ensure_future(orr.recover_async("c1", [], 1, "x"))
    ticks = 0
    t0 = time.monotonic()
    while time.monotonic() - t0 < 0.3:
        await asyncio.sleep(0.01)
        ticks += 1
    assert started.is_set() and not task.done()    # the recovery really is waiting
    assert ticks >= 10                             # and the loop ran meanwhile
    release.set()
    assert await task == {"line": "done"}


@pytest.mark.asyncio
async def test_a_failure_to_run_is_no_recovery_not_an_exception(monkeypatch):
    from app.utils import tool_result_store as store

    async def broken(*_a, **_k):
        raise RuntimeError("cannot schedule new futures after shutdown")

    monkeypatch.setattr(store, "run_on_store_pool", broken)
    assert await orr.recover_async("c1", [], 1, "x") is None
    assert "c1" not in orr._recovering


def test_trimming_the_tables_keeps_a_recovery_in_flight(monkeypatch):
    monkeypatch.setattr(orr, "_MAX_CONVERSATIONS", 3)
    for cid in ("a", "b", "c", "busy"):
        orr.stash(cid, [("span", "ph", "tb-1")])
    orr._recovering.add("busy")
    orr.stash("new", [])
    assert set(orr._alternates) == {"busy", "new"}          # the others were trimmed
    assert orr._alternates["busy"] == [("span", "ph", "tb-1")]
    assert orr._attempts["busy"] == 0 and "busy" in orr._history


def test_the_streaming_executor_recovers_off_the_loop():
    """The seam: both refusal branches (ErrorEvent and a raised refusal)."""
    src = EXECUTOR.read_text(encoding="utf-8")
    assert len(re.findall(r"await overflow_resend\.recover_async\(", src)) == 2
    assert not re.findall(r"overflow_resend\.recover\(", src)
