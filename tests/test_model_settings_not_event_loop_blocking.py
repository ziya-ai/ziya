"""POST /api/model-settings must not reinitialise the model on the event loop.

Stall-watchdog capture, 2026-12-03: the loop made no callback for over 4 s
with the MainThread inside

    update_model_settings -> _update_model_settings_locked
      -> ModelManager.initialize_model(force_reinit=True)
      -> _initialize_bedrock_model -> ensure_bedrock_data_retention_mode
      -> create_fresh_boto3_session -> botocore config load (os.path.isfile)

while three ``bedrock-connect`` workers held the GIL in ``ssl.write``.  The
reinit is synchronous: a boto3 session, then two SigV4 HTTP round trips with
a 10 s timeout each, then the provider build.  ``set_model`` has run the
same work under ``asyncio.to_thread`` for some time; this handler awaited a
local coroutine that itself awaited nothing, so its whole body ran on the
loop.  The repo-wide guard (tests/test_no_zero_await_handlers.py) counts the
awaits in the handler only, and the handler has one, so it passed.

Behavioural: the real handler is driven with ``ModelManager.initialize_model``
swapped for a probe.  Against the pre-fix file the probe runs on the loop
thread and the first two tests fail.
"""
import asyncio
import os
import threading
import time
from contextlib import contextmanager
from unittest.mock import MagicMock, patch

import pytest
from fastapi import HTTPException

from app.agents.models import ModelManager
from app.routes import model_routes


@contextmanager
def _route_env(initialize):
    with patch.object(ModelManager, "_reset_state"), \
         patch.object(ModelManager, "get_model_config",
                      return_value={"token_limit": 100000}), \
         patch.object(ModelManager, "filter_model_kwargs", return_value={}), \
         patch.object(ModelManager, "initialize_model", side_effect=initialize), \
         patch.dict(os.environ, {"ZIYA_ENDPOINT": "bedrock", "ZIYA_MODEL": "x",
                                 "ZIYA_MAX_OUTPUT_TOKENS": "1024"}):
        yield


def _settings(**body):
    return model_routes.ModelSettingsRequest(**(body or {"temperature": 0.5}))


def test_reinit_runs_off_the_event_loop_thread():
    seen = {"init": []}

    def initialize(*a, **kw):
        seen["init"].append(threading.current_thread())
        return MagicMock(model_kwargs={})

    async def main():
        seen["loop"] = threading.current_thread()
        return await model_routes.update_model_settings(_settings())

    with _route_env(initialize):
        result = asyncio.run(main())

    assert result["status"] == "success"
    assert seen["init"], "initialize_model never ran -- the seam was not exercised"
    on_loop = [t.name for t in seen["init"] if t is seen["loop"]]
    assert not on_loop, (
        "ModelManager.initialize_model ran on the event-loop thread; the body "
        "of update_model_settings must go through asyncio.to_thread")


def test_loop_serves_other_work_while_reinit_blocks():
    released = threading.Event()
    outcome = {}

    def initialize(*a, **kw):
        # Stands in for the boto3 session + retention round trips.  Only a
        # coroutine running on the loop can release it.
        outcome.setdefault("released_by_loop", released.wait(timeout=2))
        return MagicMock(model_kwargs={})

    async def main():
        async def other_request():
            await asyncio.sleep(0.05)
            released.set()

        other = asyncio.ensure_future(other_request())
        result = await model_routes.update_model_settings(_settings())
        await other
        return result

    with _route_env(initialize):
        result = asyncio.run(main())

    assert result["status"] == "success"
    assert outcome.get("released_by_loop") is True, (
        "the event loop ran nothing else while the model reinitialised")


def test_mutations_stay_serialized_once_offloaded():
    # Offloading is what makes an overlap possible: the lock has to be held
    # across the worker call, as it is for set_model.
    gate = threading.Lock()
    state = {"active": 0, "max": 0, "calls": 0}

    def initialize(*a, **kw):
        with gate:
            state["active"] += 1
            state["calls"] += 1
            state["max"] = max(state["max"], state["active"])
        time.sleep(0.05)
        with gate:
            state["active"] -= 1
        return MagicMock(model_kwargs={})

    async def main():
        return await asyncio.gather(
            model_routes.update_model_settings(_settings(temperature=0.1)),
            model_routes.update_model_settings(_settings(temperature=0.9)),
        )

    with _route_env(initialize):
        results = asyncio.run(main())

    assert [r["status"] for r in results] == ["success", "success"]
    assert state["calls"] >= 2
    assert state["max"] == 1, "two settings updates reinitialised concurrently"


def test_reinit_failure_still_surfaces_as_http_500():
    def initialize(*a, **kw):
        raise RuntimeError("Could not set Bedrock account data retention")

    async def main():
        return await model_routes.update_model_settings(_settings())

    with _route_env(initialize):
        with pytest.raises(HTTPException) as exc:
            asyncio.run(main())

    assert exc.value.status_code == 500
    assert "data retention" in exc.value.detail
