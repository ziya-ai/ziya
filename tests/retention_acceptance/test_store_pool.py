"""A turn whose tool result waits for the retained-result store leaves the
default executor free.

Stall report of 2026-12-04: tool results waiting for the store's lock held
every default-executor worker, so nothing else run through asyncio.to_thread
was served.  The store write now runs on the store's own pool
(run_on_store_pool in app/utils/tool_result_store.py).  Here the default
executor has ONE worker and another thread holds the store lock while a real
turn retains an oversized result: that worker must stay free, and the turn
must finish with a readable handle once the lock is released.
"""
import asyncio
import sys
import threading
from concurrent.futures import ThreadPoolExecutor

import pytest

from .test_provider_retention import handle_in, reconstruct, run_text, thread_text


def _threads_in_store(function):
    names = {t.ident: t.name for t in threading.enumerate()}
    found = []
    for ident, frame in sys._current_frames().items():
        while frame is not None:
            code = frame.f_code
            if code.co_name == function and code.co_filename.endswith("tool_result_store.py"):
                found.append(names.get(ident, "?"))
                break
            frame = frame.f_back
    return found


@pytest.mark.asyncio
async def test_a_turn_waiting_for_the_store_leaves_the_default_executor_free(isolated):
    root, _ = isolated
    from app.utils import tool_result_store as store
    asyncio.get_running_loop().set_default_executor(
        ThreadPoolExecutor(max_workers=1, thread_name_prefix="test-default"))
    held, release = threading.Event(), threading.Event()

    def hold():
        with store._locked():
            held.set()
            release.wait(60)

    threading.Thread(target=hold, daemon=True).start()
    assert held.wait(5)
    source = thread_text(500)
    turn = asyncio.ensure_future(run_text(root, source))
    waiting, free = [], None
    try:
        for _ in range(400):
            waiting = _threads_in_store("retain")
            if waiting or turn.done():
                break
            await asyncio.sleep(0.05)
        try:
            free = await asyncio.wait_for(asyncio.to_thread(lambda: "free"), 5)
        except asyncio.TimeoutError:
            pass
    finally:
        release.set()
    actual, _ = await asyncio.wait_for(turn, 60)
    assert waiting, "the turn never reached the store"
    assert free == "free", f"a store wait held the only default-executor worker: {waiting}"
    assert all(name.startswith("ziya-results") for name in waiting), waiting
    reconstruct(handle_in(actual), source)
