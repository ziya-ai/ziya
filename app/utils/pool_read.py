"""A blocking stream read handed to a thread pool, which knows whether a
worker has picked it up.

The Bedrock providers read each stream event with ``next()`` on a pool
thread and time the wait with ``asyncio.wait_for``.  ``wait_for`` starts
counting when the read is SUBMITTED.  With every worker parked on another
stream the read sits in the executor's queue, and that queue time was
counted as the provider being silent: at 64 concurrent streams (the old
pool size) the 65th ended with "Stream stalled - no data for 120s" although
its next event had never been asked for.

``PoolRead`` records when a worker starts the read, so a caller can tell
"waiting for a thread" (this server; keep waiting) from "the provider sent
nothing" (a stall).
"""
from __future__ import annotations

import asyncio
import time
from typing import Any, Callable, Optional

# How long a read may wait for a worker before the turn is ended with an
# error that says so.  A pool that stays full this long is not draining.
POOL_QUEUE_MAX_WAIT_S = 1800.0

# wait_for fires at or just after its deadline; a read that began before
# the poll window opened has therefore been reading for the whole window.
_WINDOW_SLACK_S = 0.25


class PoolRead:
    """``fn`` submitted to ``executor``; ``future`` resolves to its result."""

    def __init__(self, loop: asyncio.AbstractEventLoop, executor: Any,
                 fn: Callable[[], Any]) -> None:
        self.submitted_at = time.monotonic()
        self.started_at: Optional[float] = None

        def _run() -> Any:
            self.started_at = time.monotonic()
            return fn()

        self.future: "asyncio.Future[Any]" = asyncio.ensure_future(
            loop.run_in_executor(executor, _run))

    @property
    def queued(self) -> bool:
        """No worker has started the read yet."""
        return self.started_at is None

    def queued_for(self) -> float:
        """Seconds spent (so far) waiting for a worker."""
        return (self.started_at or time.monotonic()) - self.submitted_at

    def reading_for(self) -> float:
        """Seconds a worker has been blocked in the read; 0 while queued."""
        return 0.0 if self.started_at is None else time.monotonic() - self.started_at

    def silence_step(self, poll: float) -> float:
        """Provider silence to add after a poll of ``poll`` seconds timed
        out: the whole window when the read was already running, the part
        since it started when a worker took it mid-window, 0 while queued."""
        if self.queued:
            return 0.0
        reading = self.reading_for()
        slack = min(_WINDOW_SLACK_S, poll / 10.0)
        return float(poll) if reading >= poll - slack else reading


def pool_full_message(waited: float, pool_size: int,
                      env_var: str = "BEDROCK_THREAD_POOL_SIZE") -> str:
    return (f"No free stream reader thread for {int(waited)}s: all {pool_size} are "
            f"busy with other running turns. The model was not slow; this server is "
            f"at its concurrent-stream limit. Raise {env_var} and restart, or run "
            f"fewer turns at once.")
