"""PoolRead (app/utils/pool_read.py): a stream read waiting for a pool
thread is not the provider being silent."""
import asyncio
import threading
import time
from concurrent.futures import ThreadPoolExecutor

from app.utils.pool_read import PoolRead, pool_full_message


async def _until(pred, timeout=3.0):
    end = time.monotonic() + timeout
    while not pred():
        assert time.monotonic() < end, "timed out"
        await asyncio.sleep(0.005)


async def test_a_read_behind_a_full_pool_is_queued_and_adds_no_silence():
    pool = ThreadPoolExecutor(max_workers=1)
    release = threading.Event()
    loop = asyncio.get_running_loop()
    try:
        blocker = PoolRead(loop, pool, lambda: release.wait(5))
        await _until(lambda: not blocker.queued)
        read = PoolRead(loop, pool, lambda: "event")
        await asyncio.sleep(0.1)
        # The pool's only worker is parked: the read has not begun.
        assert read.queued and read.reading_for() == 0.0
        assert read.queued_for() >= 0.1
        assert read.silence_step(0.1) == 0.0
        # The parked one, by contrast, has been silent for the whole window.
        assert blocker.silence_step(0.1) == 0.1
        release.set()
        assert await read.future == "event"
        assert not read.queued
        frozen = read.queued_for()
        await asyncio.sleep(0.02)
        assert read.queued_for() == frozen      # stops counting once started
    finally:
        release.set()
        pool.shutdown(wait=False)


async def test_a_read_taken_mid_window_counts_only_the_time_since_it_started():
    pool = ThreadPoolExecutor(max_workers=1)
    release = threading.Event()
    try:
        read = PoolRead(asyncio.get_running_loop(), pool, lambda: release.wait(5))
        await _until(lambda: not read.queued)
        await asyncio.sleep(0.05)
        step = read.silence_step(120)
        assert 0.05 <= step < 5                 # not the whole 120 s window
    finally:
        release.set()
        pool.shutdown(wait=False)


def test_the_error_names_the_pool_and_the_setting():
    text = pool_full_message(1800.4, 256)
    assert "1800s" in text and "256" in text and "BEDROCK_THREAD_POOL_SIZE" in text
    assert "stalled" not in text.lower()
