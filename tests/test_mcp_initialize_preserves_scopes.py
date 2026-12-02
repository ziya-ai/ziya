"""Baseline initialization must not collapse project/session-bound clients."""
import asyncio
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from app.mcp import manager as mod


@pytest.mark.asyncio
async def test_repeated_initialize_preserves_multi_root_routing(monkeypatch, tmp_path):
    created = []

    class Client:
        def __init__(self, config):
            self.server_config = config
            self.is_connected = True
            self.tools = [SimpleNamespace(
                name="probe", inputSchema={"type": "object", "properties": {}},
            )]
            self.disconnect = AsyncMock()
            created.append(self)

        async def connect(self):
            await asyncio.sleep(0)
            return True

        async def call_tool(self, name, arguments):
            assert name == "probe"
            assert arguments == {}  # No root override accepted by this tool.
            return {"instance": id(self),
                    "root": self.server_config["env"]["ZIYA_USER_CODEBASE_DIR"]}

    monkeypatch.setattr(mod, "MCPClient", Client)
    monkeypatch.setattr(mod, "get_dynamic_loader",
                        lambda: SimpleNamespace(get_tool=lambda name: None))
    monkeypatch.setattr(mod, "build_task_scope_envelope", lambda: None)
    monkeypatch.setattr("app.mcp.permissions.get_permissions_manager", lambda:
                        SimpleNamespace(get_permissions=lambda: {
                            "defaults": {"tool": "enabled"}, "servers": {},
                        }))
    monkeypatch.setattr("app.utils.capability_usage.record_mcp_use", lambda *args: None)

    m = mod.MCPManager.__new__(mod.MCPManager)
    m._lifecycle_lock = None
    m.is_initialized = True
    m.server_configs = {"probe_server": {
        "workspace_scoped": True,
        "env": {"ZIYA_USER_CODEBASE_DIR": str(tmp_path / "startup")},
    }}
    baseline = Client(m.server_configs["probe_server"])
    m.clients = {"probe_server": baseline}
    m.workspace_scoped_clients = {}
    m._workspace_instance_last_used = {}
    m._workspace_reaper_task = None
    m._last_workspace_cleanup = time.time()
    m._workspace_reaper_interval = 1000000
    m._quarantined_servers = set()
    m.tool_timeout = 10
    m._apply_escalation_overlay = lambda *args: None
    m._ensure_workspace_reaper = lambda: None
    m.invalidate_tools_cache = lambda: None
    m._exceeds_turn_ceiling = lambda *args: False
    m._is_repetitive_call = lambda *args: False
    m._initialize_locked = AsyncMock(return_value=True)
    m._cleanup_stuck_external_servers = AsyncMock()
    a, b = str(tmp_path / "a"), str(tmp_path / "b")
    scopes = [(a, "c1"), (b, "c1"), (a, "c2")]

    async def call(root, conversation):
        return await m.call_tool(
            "probe", {"_workspace_path": root, "conversation_id": conversation},
            server_name="probe_server",
        )

    try:
        first = await asyncio.gather(*(call(*scope) for scope in scopes))
        assert len({r["instance"] for r in first}) == 3
        assert [r["root"] for r in first] == [a, b, a]
        pool = dict(m.workspace_scoped_clients["probe_server"])
        assert len(created) == 4  # Baseline plus three distinct scope clients.
        assert all(await asyncio.gather(*(m.initialize() for _ in range(4))))
        m._initialize_locked.assert_not_awaited()
        assert m.clients["probe_server"] is baseline
        assert m.workspace_scoped_clients["probe_server"] == pool
        assert await asyncio.gather(*(call(*scope) for scope in scopes)) == first
        assert len(created) == 4
        for client in created:
            client.disconnect.assert_not_awaited()
    finally:
        await m.shutdown()
    for client in created:
        client.disconnect.assert_awaited_once()
    assert not m.clients and not m.workspace_scoped_clients
