"""Memory feedback runs on its own pool, not the default executor.

Stall reports of 2026-12-08: a default-executor worker was held in
``_apply_feedback_sync`` -> ``embed_text`` (a Bedrock read) while the
executor was full.  A run makes up to 80 such calls in a row.
"""
import asyncio
import contextvars
import threading
from concurrent.futures import ThreadPoolExecutor

import pytest

from app.memory import feedback as fb

_marker = contextvars.ContextVar("feedback_pool_test", default="unset")


@pytest.fixture(autouse=True)
def home(tmp_path, monkeypatch):
    monkeypatch.setenv("ZIYA_HOME", str(tmp_path / "home"))


def test_feedback_runs_on_its_own_pool_with_the_callers_context(monkeypatch):
    seen = {}

    def sync(conversation_id, response_text, use_threshold=None):
        seen["thread"] = threading.current_thread().name
        seen["marker"] = _marker.get()
        seen["args"] = (conversation_id, response_text, use_threshold)
        return {"loaded": 1, "used": 0, "errors": 0}

    monkeypatch.setattr(fb, "_apply_feedback_sync", sync)

    async def main():
        _marker.set("from the turn")
        return await fb.apply_feedback("conv-1", "the answer", 0.6)

    assert asyncio.run(main()) == {"loaded": 1, "used": 0, "errors": 0}
    assert seen["args"] == ("conv-1", "the answer", 0.6)
    assert seen["thread"].startswith("ziya-memory-feedback")
    assert seen["marker"] == "from the turn"


def test_feedback_finishes_while_the_default_executor_is_full(monkeypatch):
    monkeypatch.setattr(fb, "_apply_feedback_sync", lambda *a, **k: {"loaded": 0, "used": 0, "errors": 0})
    release = threading.Event()

    async def main():
        loop = asyncio.get_running_loop()
        loop.set_default_executor(ThreadPoolExecutor(max_workers=1))
        blocker = asyncio.ensure_future(asyncio.to_thread(release.wait, 10))
        try:
            return await asyncio.wait_for(fb.apply_feedback("conv-1", "x"), timeout=3)
        finally:
            release.set()
            await blocker

    assert asyncio.run(main()) == {"loaded": 0, "used": 0, "errors": 0}
