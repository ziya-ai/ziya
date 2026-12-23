"""Sticky tool gates survive concurrent detection for one conversation.

The session signals are detected on the turn pool (``run_on_turn_executor``
in ``StreamingToolExecutor._load_and_prepare_tools``), and the lanes of a
Task Card fan-out share one conversation id (the run id).  The sticky
record was a pop-then-reinsert on a plain dict: two lanes each took the
record out, and the one that put it back last dropped the gate the other
had just opened.  A gate that closes again changes the tool list, which
heads the cached request prefix.

``_SlowDict`` holds each thread between its pop and its reinsert, so the
overlap happens every time and the test does not depend on scheduling.
"""
import asyncio
import contextlib
import contextvars
import threading
import time

import pytest

from app.utils import tool_gating
from app.utils.tool_gating import SessionSignals, detect_session_signals
from app.utils.turn_executor import run_on_turn_executor

CONV = "run-lanes"


class _SlowDict(dict):
    """A dict whose pop returns late, as a thread that loses the GIL does."""

    def pop(self, *args):
        value = super().pop(*args)
        time.sleep(0.05)
        return value


@pytest.fixture(autouse=True)
def _store(monkeypatch):
    monkeypatch.delenv("ZIYA_TOOL_GATING", raising=False)
    monkeypatch.setattr(tool_gating, "_sticky_open", _SlowDict())
    monkeypatch.setattr(tool_gating, "_in_task_run", lambda: False)


def _together(*signals):
    gate = threading.Barrier(len(signals))

    def lane(sig):
        gate.wait(5)
        tool_gating._remember_and_widen(CONV, sig)

    threads = [threading.Thread(target=lane, args=(s,)) for s in signals]
    for t in threads:
        t.start()
    for t in threads:
        t.join(10)


def test_two_lanes_opening_different_gates_keep_both():
    _together(SessionSignals(shadow_sessions=True), SessionSignals(pdf_relevant=True))
    after = tool_gating._remember_and_widen(CONV, SessionSignals())
    assert after.shadow_sessions and after.pdf_relevant
    assert not after.in_task_run                     # only what was seen is open


def test_without_the_lock_the_same_overlap_loses_a_gate(monkeypatch):
    """Control: the fixture does produce the overlap the lock prevents."""
    monkeypatch.setattr(tool_gating, "_sticky_lock", contextlib.nullcontext())
    _together(SessionSignals(shadow_sessions=True), SessionSignals(pdf_relevant=True))
    after = tool_gating._remember_and_widen(CONV, SessionSignals())
    assert not (after.shadow_sessions and after.pdf_relevant)


async def test_lanes_detecting_on_the_turn_pool_keep_each_others_gates(monkeypatch):
    """The path the executor takes: detect_session_signals on the turn pool,
    two lanes of one run at once, each seeing a different signal."""
    shadow = contextvars.ContextVar("shadow", default=False)
    monkeypatch.setattr(tool_gating, "_shadow_sessions_live", lambda: shadow.get())
    threads = []

    async def lane(live, text):
        shadow.set(live)                             # this task's context only

        def detect():
            threads.append(threading.current_thread())
            return detect_session_signals(
                messages=[{"role": "user", "content": text}], conversation_id=CONV)

        return await run_on_turn_executor(detect)

    await asyncio.gather(lane(True, "look at the terminal"), lane(False, "read spec.pdf"))
    assert len(threads) == 2 and threading.main_thread() not in threads
    after = detect_session_signals(messages=[], conversation_id=CONV)
    assert after.shadow_sessions and after.pdf_relevant
