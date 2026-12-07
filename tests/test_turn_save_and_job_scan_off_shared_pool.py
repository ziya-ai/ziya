"""Stall reports of 2026-12-06.

Startup: the lifespan re-attached managed jobs on the event loop, reading
every job.json (2,773 in one project) before the server could serve.

Running: seven server-started turns of one project queued on the project's
chat-record lock from default-executor workers, holding 7 of 22.  Their
saves now run on a pool of their own.
"""
import asyncio
import inspect
import threading

from app.utils import server_turn


def _writer(monkeypatch):
    w = server_turn.ServerTurnWriter("proj", "conv")
    seen = []
    monkeypatch.setattr(w, "_persist",
                        lambda *a: seen.append(threading.current_thread().name))
    return w, seen


def test_a_checkpoint_saves_on_the_turn_save_pool(monkeypatch):
    w, seen = _writer(monkeypatch)

    async def go():
        w._checkpoint(force=True)
        assert w._inflight is not None               # control: a save was started
        await w._inflight
    asyncio.run(go())
    assert len(seen) == 1 and seen[0].startswith("ziya-turn-save"), seen


def test_saves_waiting_on_the_record_lock_leave_the_default_executor_free(monkeypatch):
    release = threading.Event()
    writers = []
    for n in range(server_turn.SAVE_POOL_WORKERS + 3):  # more than the pool
        w = server_turn.ServerTurnWriter("proj", f"conv-{n}")
        monkeypatch.setattr(w, "_persist", lambda *a: release.wait(10))
        writers.append(w)

    async def go():
        loop = asyncio.get_running_loop()
        from concurrent.futures import ThreadPoolExecutor
        loop.set_default_executor(ThreadPoolExecutor(max_workers=2))
        for w in writers:
            w._checkpoint(force=True)
        await asyncio.sleep(0.1)                     # every save is waiting
        try:
            # A to_thread job still starts at once: no default worker is held.
            return await asyncio.wait_for(asyncio.to_thread(lambda: "ran"), 2)
        finally:
            release.set()
            await asyncio.gather(*(w._inflight for w in writers))
    assert asyncio.run(go()) == "ran"


def test_a_closing_save_runs_on_the_pool_too(monkeypatch):
    w, seen = _writer(monkeypatch)
    monkeypatch.setattr(w, "_end_status", lambda how: "complete")

    async def go():
        try:
            await w._finish("complete")
        except Exception:  # noqa: BLE001 -- what follows the save is not under test
            pass
    asyncio.run(go())
    assert seen and seen[0].startswith("ziya-turn-save"), seen


def test_no_save_is_sent_to_to_thread():
    src = inspect.getsource(server_turn.ServerTurnWriter)
    assert "asyncio.to_thread(self._persist" not in src
    assert src.count("_on_save_pool(") == 3


def test_lifespan_reattaches_jobs_off_the_event_loop():
    from pathlib import Path
    src = (Path(server_turn.__file__).parents[1] / "server.py").read_text()
    life = src[src.index("async def lifespan"):]
    at = life.index("get_job_manager().scan")
    line = life[life.rindex("\n", 0, at):life.index("\n", at)]
    assert "await asyncio.to_thread(get_job_manager().scan, _root)" in line
    assert "asyncio.create_task(_reattach_jobs())" in life
    assert "_n = get_job_manager().scan(_root)" not in life
