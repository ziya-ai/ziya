"""Bead tools and emit_artifact do their storage work off the event loop.

``tool_execution`` awaits a builtin tool's ``execute`` on the loop.  The bead
tools and emit_artifact awaited nothing, so their chat-record reads, their
writes and their waits for a file lock all ran there (stall hunt of
2026-12-04: ``bead_create`` 34 ms idle, 2.7 s beside one CPU-bound thread;
an ``output_store.append`` behind a lock held 3 s stopped the loop 3 s).

The storage layer is replaced by a function that takes 0.4 s, standing for a
slow disk or a held lock, and the event loop is watched while the real
``execute`` runs.
"""
import asyncio
import contextvars
import threading
import time

import pytest

from app.mcp.tools.bead_tools import BeadCompleteTool, BeadCreateTool, BeadStatusTool
from app.mcp.tools.emit_artifact import EmitArtifactTool
from app.models.bead import BeadTree
from app.utils import task_artifacts

SLOW_S = 0.4


async def _max_loop_gap_during(coro):
    """Run ``coro`` and return (result, longest gap between loop ticks)."""
    gaps, stop = [], False

    async def ticker():
        last = time.perf_counter()
        while not stop:
            await asyncio.sleep(0.01)
            now = time.perf_counter()
            gaps.append(now - last)
            last = now

    task = asyncio.create_task(ticker())
    await asyncio.sleep(0.05)
    gaps.clear()
    try:
        result = await coro
    finally:
        stop = True
        await task
    return result, max(gaps)


@pytest.fixture
def slow_bead_storage(monkeypatch):
    monkeypatch.delenv("ZIYA_EPHEMERAL", raising=False)
    monkeypatch.delenv("ZIYA_EPHEMERAL_MODE", raising=False)
    calls = []

    def load(chat_storage=None, conversation_id=None):
        calls.append(("load", threading.get_ident()))
        time.sleep(SLOW_S)
        return BeadTree()

    def save(tree, chat_storage=None, conversation_id=None):
        calls.append(("save", threading.get_ident()))
        time.sleep(SLOW_S)

    monkeypatch.setattr("app.storage.beads.load_bead_tree", load)
    monkeypatch.setattr("app.storage.beads.save_bead_tree", save)
    monkeypatch.setattr("app.storage.beads.get_conversation_message_count", lambda cid: 3)
    return calls


@pytest.mark.parametrize("tool, kwargs, expected", [
    (BeadStatusTool, {}, ["load"]),
    (BeadCreateTool, {"content": "follow up", "status": "parked"}, ["load", "save"]),
    (BeadCompleteTool, {}, ["load"]),   # nothing active to complete: no save
])
async def test_bead_tool_storage_runs_off_the_loop(slow_bead_storage, tool, kwargs, expected):
    loop_thread = threading.get_ident()
    result, gap = await _max_loop_gap_during(tool().execute(conversation_id="c1", **kwargs))
    assert [name for name, _ in slow_bead_storage] == expected      # the storage path ran
    assert all(ident != loop_thread for _, ident in slow_bead_storage)
    assert gap < SLOW_S / 2, f"event loop stopped for {gap * 1000:.0f} ms"
    assert isinstance(result, dict)


async def test_bead_create_still_saves_the_bead(slow_bead_storage, monkeypatch):
    saved = []
    monkeypatch.setattr("app.storage.beads.save_bead_tree",
                        lambda tree, chat_storage=None, conversation_id=None: saved.append(tree))
    out = await BeadCreateTool().execute(conversation_id="c1", content="park me", status="parked")
    assert out["ok"] is True and out["status"] == "parked"
    assert [b.content for b in saved[0].beads] == ["park me"]
    assert saved[0].beads[0].message_index == 4             # the seam after the in-flight turn


async def test_emit_artifact_store_wait_does_not_stop_the_loop(monkeypatch):
    loop_thread = threading.get_ident()
    seen = []
    real_emit = task_artifacts.emit_part

    def slow_emit(part):
        seen.append(threading.get_ident())
        time.sleep(SLOW_S)                 # a contracted part waiting for the output store's lock
        return real_emit(part)

    monkeypatch.setattr(task_artifacts, "emit_part", slow_emit)
    token = task_artifacts.start_artifact_collection(block_id="b1")
    try:
        result, gap = await _max_loop_gap_during(
            EmitArtifactTool().execute(name="note", part_type="text", text="a finding"))
        parts = task_artifacts.finish_artifact_collection(token)
        token = None
    finally:
        if token is not None:
            task_artifacts.finish_artifact_collection(token)
    assert seen and seen[0] != loop_thread
    assert gap < SLOW_S / 2, f"event loop stopped for {gap * 1000:.0f} ms"
    assert "recorded" in result["content"][0]["text"]
    assert [p["name"] for p in parts] == ["note"]           # the part reached the collector


def test_parallel_emits_cannot_exceed_the_part_budget(monkeypatch):
    """Two emits of one task now run on worker threads.  The budget check and
    the append must be one step, or both pass the check before either adds."""
    monkeypatch.setattr(task_artifacts, "MAX_PARTS_PER_TASK", 1)

    class SlowList(list):
        def append(self, item):
            time.sleep(0.05)               # widen the window between check and append
            super().append(item)

    token = task_artifacts.start_artifact_collection(block_id="b1")
    try:
        state = task_artifacts._collector.get()
        state["parts"] = SlowList()
        results = []

        def emit(i):
            results.append(task_artifacts.emit_part(
                {"name": f"p{i}", "part_type": "text", "text": "x"}))

        threads = [threading.Thread(target=contextvars.copy_context().run, args=(emit, i))
                   for i in range(4)]
        [t.start() for t in threads]
        [t.join() for t in threads]
        assert len(state["parts"]) == 1
        assert sorted(ok for ok, _ in results) == [False, False, False, True]
    finally:
        task_artifacts.finish_artifact_collection(token)
