"""
Model (re)initialisation must not force a full garbage collection.

Stall-watchdog capture, 2026-12-02: the event loop made no callback for
over 4 s inside ``update_model_settings -> ModelManager.initialize_model ->
gc.collect()``.  Measured on that server (25.8M tracked objects), one forced
collection took 20 s, and a settings change ran two of them (three with a
thinking-mode change); a model switch ran five.  ``gc.collect()`` holds the
GIL for the whole pass, so running it in a worker thread, as ``set_model``
does, freezes the event loop just the same.

The collections bought nothing: CPython frees what a reinit drops by
reference count, and collects cycles on its own schedule.  Same finding as
``CustomBedrockClient.__init__`` (tests/test_executor_construction_off_loop.py).

The same forced collection ran once at startup, when MCP became ready
(``app/server.py``); it is covered here as well.
"""
import ast
import asyncio
import gc
import os
import sys
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

import app
from app.agents.models import ModelManager

APP = Path(app.__file__).resolve().parent
MODULES = ("agents/models.py", "routes/model_routes.py", "server.py")


class _Collections:
    """Stands in for ``gc.collect`` and records the calls made from app code
    (a library collecting during the test is not what is asserted)."""

    def __init__(self):
        self.callers = []

    def __call__(self, *args, **kwargs):
        frame = sys._getframe(1)
        filename = frame.f_code.co_filename
        if str(APP) in filename:
            self.callers.append(f"{Path(filename).name}:{frame.f_code.co_name}")
        return 0


@pytest.fixture
def collections():
    rec = _Collections()
    with patch.object(gc, "collect", rec):
        yield rec


def _forced_collections(path: Path):
    tree = ast.parse(path.read_text())
    return tree, [
        node.lineno for node in ast.walk(tree)
        if isinstance(node, ast.Call)
        and isinstance(node.func, ast.Attribute) and node.func.attr == "collect"
        and isinstance(node.func.value, ast.Name) and node.func.value.id == "gc"
    ]


@pytest.mark.parametrize("rel", MODULES)
def test_no_gc_collect_call_in_the_model_init_modules(rel):
    tree, lines = _forced_collections(APP / rel)
    names = {n.name for n in ast.walk(tree)
             if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))}
    # Positive: this is the module the request path runs through.
    assert names & {"initialize_model", "update_model_settings",
                    "_initialize_mcp_background"}, rel
    assert lines == [], f"{rel} calls gc.collect() at lines {lines}"


def test_an_initialised_model_is_returned_without_a_collection(collections, monkeypatch):
    monkeypatch.delenv("UVICORN_NO_MODEL_INIT", raising=False)
    model = object()
    with patch.dict(ModelManager._state, {"model": model, "process_id": os.getpid()}):
        assert ModelManager.initialize_model() is model
        assert ModelManager.get_model_with_stop(None) is model
    assert collections.callers == []


def test_a_settings_reinit_builds_the_model_without_a_collection(collections, monkeypatch):
    """The reported path: /api/model-settings forces a reinit with the
    request's settings."""
    monkeypatch.setenv("ZIYA_ENDPOINT", "bedrock")
    monkeypatch.setenv("ZIYA_MODEL", ModelManager.DEFAULT_MODELS["bedrock"])
    model = object()
    settings = {"temperature": 0.5}
    with patch.dict(ModelManager._state, dict(ModelManager._state)), \
         patch.object(ModelManager, "_initialize_bedrock_model",
                      return_value=model) as build:
        assert ModelManager.initialize_model(
            force_reinit=True, settings_override=settings) is model
        assert ModelManager._state["model"] is model
    # Seam: the request's settings reach the provider initialiser.
    assert build.call_count == 1
    assert build.call_args.kwargs["settings_override"] == settings
    assert collections.callers == []


def test_the_bedrock_initialiser_does_not_open_with_a_collection(collections, monkeypatch):
    """``_initialize_bedrock_model`` is the second stop on the same path.
    It is stopped at its first external call, which is after where the
    collection was."""
    class _Stop(Exception):
        pass

    monkeypatch.delenv("ZIYA_AWS_PROFILE", raising=False)
    config = {"model_id": "anthropic.test-model", "region": "us-west-2"}
    with patch.dict(ModelManager._state, dict(ModelManager._state)), \
         patch.dict(os.environ, {"AWS_REGION": "us-west-2"}), \
         patch.object(ModelManager, "_get_region_specific_model_id_with_region_update",
                      side_effect=_Stop) as reached:
        with pytest.raises(_Stop):
            ModelManager._initialize_bedrock_model(config, "test-model")
    assert reached.call_count == 1
    assert collections.callers == []


def test_set_model_does_not_open_with_a_collection(collections):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from app.routes.model_routes import router
    api = FastAPI()
    api.include_router(router)
    response = TestClient(api).post("/api/set-model", json={"model_id": ""})
    # Positive: the handler body ran and refused the empty id.
    assert response.status_code in (400, 500)
    assert "model" in response.text.lower()
    assert collections.callers == []


def test_mcp_startup_does_not_force_a_collection(collections):
    import app.server as server
    manager = MagicMock()
    manager.initialize = AsyncMock(return_value=True)
    manager.is_initialized = True
    manager.get_server_status.return_value = {"shell": {"connected": True, "tools": 2}}
    manager.server_configs = {"shell": {}}
    pool = MagicMock()
    with patch("app.mcp.manager.get_mcp_manager", return_value=manager), \
         patch("app.mcp.signing.get_session_secret"), \
         patch("app.mcp.connection_pool.get_connection_pool", return_value=pool), \
         patch.object(server, "_check_and_print_completion_banner") as banner, \
         patch.object(server, "_mcp_ready", False):
        asyncio.run(server._initialize_mcp_background())
        # Positive: startup ran through to the point where MCP is marked ready.
        assert server._mcp_ready is True
    assert manager.initialize.await_count == 1
    pool.set_server_configs.assert_called_once_with({"shell": {}})
    assert banner.call_count == 1
    assert collections.callers == []
