"""Repeated startup must retain client ownership, including queued callers."""
import asyncio
import sys
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from app.mcp import manager as mod


@pytest.fixture
def manager(monkeypatch):
    m = mod.MCPManager.__new__(mod.MCPManager)
    m._lifecycle_lock = None
    m.is_initialized = False
    m.config_path = None
    m.clients = {}
    m.workspace_scoped_clients = {}
    m._workspace_reaper_task = None
    m._server_enabled_overrides = {}
    m.builtin_server_definitions = {
        "time": {"builtin": True, "command": sys.executable,
                 "args": [mod.__file__]},
    }
    m.refresh_config_path = lambda: None
    m._apply_escalation_overlay = lambda *args: None
    m.invalidate_tools_cache = lambda: None
    monkeypatch.setattr(mod, "ziya_env", lambda *args: True)
    import app.plugins
    monkeypatch.setattr(app.plugins, "get_active_config_providers", lambda: [])

    created = []

    def client(config):
        instance = SimpleNamespace(
            is_connected=False, tools=[], server_config=config,
            disconnect=AsyncMock(),
        )
        created.append(instance)
        return instance

    async def connect(name, instance):
        await asyncio.sleep(0)  # Let other initialize calls queue on the lock.
        instance.is_connected = True
        return True

    monkeypatch.setattr(mod, "MCPClient", client)
    m._connect_server = AsyncMock(side_effect=connect)
    return m, created


@pytest.mark.asyncio
async def test_repeated_initialize_keeps_the_live_client(manager):
    m, created = manager
    assert await m.initialize()
    first = m.clients["time"]
    assert first.is_connected and m.is_initialized
    assert await m.initialize()
    assert m.clients["time"] is first
    assert created == [first]
    m._connect_server.assert_awaited_once()
    first.disconnect.assert_not_awaited()


@pytest.mark.asyncio
async def test_queued_initializers_connect_only_once(manager):
    m, created = manager
    results = await asyncio.wait_for(
        asyncio.gather(*(m.initialize() for _ in range(6))), timeout=5,
    )
    assert all(results) and m.is_initialized
    assert len(created) == 1 and m.clients["time"] is created[0]
    m._connect_server.assert_awaited_once()


@pytest.mark.asyncio
async def test_shutdown_allows_deliberate_reinitialization(manager):
    m, created = manager
    assert await m.initialize()
    first = m.clients["time"]
    await m.shutdown()
    first.disconnect.assert_awaited_once()
    assert not m.is_initialized and not m.clients
    assert await m.initialize()
    assert m.clients["time"] is not first
    assert len(created) == 2 and m._connect_server.await_count == 2


@pytest.mark.asyncio
async def test_failed_initialization_can_be_attempted_again(manager, monkeypatch):
    m, _ = manager
    attempt = AsyncMock(side_effect=[False, True])
    monkeypatch.setattr(m, "_initialize_locked", attempt)
    assert await m.initialize() is False
    assert await m.initialize() is True
    assert attempt.await_count == 2
