"""
A model-settings change must not rebuild the model on the event loop.

``POST /api/model-settings`` ends in ``ModelManager.initialize_model(
force_reinit=True)``, which builds a provider: a boto3 session, a credential
check and, for some models, an account data-retention call.  ``set_model``
ran the same work in a worker thread; this handler ran it in the coroutine,
so every request waited for it (stall-watchdog capture 2026-12-02, the frame
under ``_update_model_settings_locked``).

The model mutation lock must still be held for the whole rebuild, so a
concurrent ``set_model`` cannot interleave with it.
"""
import asyncio
import os
import threading
from unittest.mock import MagicMock, patch

from app.routes import model_routes

MM_PATCH = "app.routes.model_routes.ModelManager"
ENV = {"ZIYA_ENDPOINT": "bedrock", "ZIYA_MODEL": "sonnet4.6",
       "ZIYA_MAX_OUTPUT_TOKENS": "8192"}


def _manager(on_init):
    mm = MagicMock()
    mm.get_model_config.return_value = {"model_id": "anthropic.test", "family": "claude"}
    mm.filter_model_kwargs.return_value = {"temperature": 0.5, "max_tokens": 8192}
    model = MagicMock()
    model.model.model_kwargs = {"temperature": 0.5, "max_tokens": 8192}

    def init(**kwargs):
        on_init(kwargs)
        return model

    mm.initialize_model.side_effect = init
    return mm, model


def _settings():
    return model_routes.ModelSettingsRequest(temperature=0.5, max_output_tokens=8192)


def test_the_settings_reinit_runs_off_the_event_loop():
    built, seen = [], {}
    mm, model = _manager(lambda kwargs: built.append((threading.get_ident(), kwargs)))

    async def main():
        seen["loop_thread"] = threading.get_ident()
        return await model_routes.update_model_settings(_settings())

    with patch(MM_PATCH, mm), patch("app.agents.agent.model", model), \
         patch.dict(os.environ, ENV):
        result = asyncio.run(main())

    # Positive: the request completed and its settings reached the rebuild.
    assert result["status"] == "success"
    assert result["settings"]["temperature"] == 0.5
    assert len(built) == 1, built
    ident, kwargs = built[0]
    assert kwargs["force_reinit"] is True
    assert kwargs["settings_override"]["max_output_tokens"] == 8192
    assert ident != seen["loop_thread"], (
        "initialize_model ran on the event loop thread")


def test_the_loop_keeps_running_and_the_lock_stays_held_during_the_rebuild():
    entered, release = threading.Event(), threading.Event()
    seen = {}

    def slow_init(kwargs):
        entered.set()
        # Only the event loop can set ``release``.  If this call is ON the
        # loop, nothing can, and the wait times out.
        seen["released_by_the_loop"] = release.wait(2.0)

    mm, model = _manager(slow_init)

    async def main():
        request = asyncio.create_task(model_routes.update_model_settings(_settings()))
        for _ in range(400):
            if entered.is_set() or request.done():
                break
            await asyncio.sleep(0.005)
        seen["lock_held_during_rebuild"] = model_routes._model_mutation_lock.locked()
        release.set()
        return await request

    with patch(MM_PATCH, mm), patch("app.agents.agent.model", model), \
         patch.dict(os.environ, ENV):
        result = asyncio.run(main())

    assert result["status"] == "success"
    assert entered.is_set()
    assert seen["released_by_the_loop"] is True, (
        "the event loop did not run while the model was being rebuilt")
    assert seen["lock_held_during_rebuild"] is True
    assert model_routes._model_mutation_lock.locked() is False
