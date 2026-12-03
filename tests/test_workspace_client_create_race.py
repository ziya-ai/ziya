"""
Two calls that arrive together must not start two subprocesses for one
workspace instance.

``_get_or_create_workspace_client`` looked the instance up, awaited
``client.connect()`` and only then registered the client.  A parallel tool
group on a conversation with no live instance (its first shell calls, or the
first after the 5-minute idle reap) put several callers inside that gap.
Each started a subprocess and the last registration replaced the others.
The replaced clients were still connected but no longer in
``workspace_scoped_clients``, so the reaper never saw them and their
subprocesses lived until the server exited.  Observed 2026-12-03 on a
31-hour-old server: two ``shell_server.py`` children with the same start
second, alive 8 hours later.
"""
import asyncio

import pytest

import app.mcp.manager as mgr_mod
from app.mcp.manager import MCPManager

WS = "/tmp/project-under-test"


class _Client:
    created = []
    connecting = 0
    peak_connecting = 0
    connect_result = True

    def __init__(self, config):
        self.server_config = config
        self.is_connected = False
        self.disconnected = False
        self._pending = {}
        _Client.created.append(self)

    async def connect(self):
        _Client.connecting += 1
        _Client.peak_connecting = max(_Client.peak_connecting, _Client.connecting)
        try:
            await asyncio.sleep(0.01)  # the handshake: where a second caller slipped in
        finally:
            _Client.connecting -= 1
        self.is_connected = bool(_Client.connect_result)
        return _Client.connect_result

    async def disconnect(self):
        self.disconnected = True
        self.is_connected = False

    def _is_process_healthy(self):
        return True


@pytest.fixture
def manager(monkeypatch):
    _Client.created = []
    _Client.connecting = _Client.peak_connecting = 0
    _Client.connect_result = True
    monkeypatch.setattr(mgr_mod, "MCPClient", _Client)
    m = MCPManager()
    m.workspace_scoped_clients = {}
    m._workspace_instance_last_used = {}
    m.server_configs = {"shell": {"command": "python", "args": ["shell_server.py"], "env": {}}}
    monkeypatch.setattr(m, "_apply_escalation_overlay", lambda env, name: None)
    monkeypatch.setattr(m, "_ensure_workspace_reaper", lambda: None)
    return m


def _registered(m):
    return [c for inst in m.workspace_scoped_clients.values() for c in inst.values()]


def _unreachable(m):
    """Clients with a live subprocess that nothing can reap."""
    held = _registered(m)
    return [c for c in _Client.created if c not in held and not c.disconnected]


@pytest.mark.asyncio
async def test_concurrent_calls_for_one_instance_start_one_subprocess(manager):
    results = await asyncio.gather(*(
        manager._get_or_create_workspace_client("shell", WS, session_id="conv-1")
        for _ in range(4)))
    # Positive: every caller got a connected client.
    assert all(r is not None and r.is_connected for r in results)
    assert len(_Client.created) == 1, f"{len(_Client.created)} subprocesses started"
    assert all(r is results[0] for r in results)
    assert _registered(manager) == [results[0]]
    assert _unreachable(manager) == []


@pytest.mark.asyncio
async def test_different_conversations_still_connect_at_the_same_time(manager):
    a, b = await asyncio.gather(
        manager._get_or_create_workspace_client("shell", WS, session_id="conv-1"),
        manager._get_or_create_workspace_client("shell", WS, session_id="conv-2"))
    assert a is not b and a.is_connected and b.is_connected
    assert sorted(map(id, _registered(manager))) == sorted([id(a), id(b)])
    # Not one global lock: the two handshakes overlapped.
    assert _Client.peak_connecting == 2


@pytest.mark.asyncio
async def test_a_failed_connect_does_not_wedge_the_instance(manager):
    _Client.connect_result = False
    failed = await asyncio.gather(*(
        manager._get_or_create_workspace_client("shell", WS, session_id="conv-1")
        for _ in range(2)))
    assert failed == [None, None]
    assert _registered(manager) == []
    assert _unreachable(manager) == []      # each failed client was torn down

    _Client.connect_result = True
    client = await manager._get_or_create_workspace_client("shell", WS, session_id="conv-1")
    assert client is not None and client.is_connected
    assert _registered(manager) == [client]
    # No per-conversation lock is left behind.
    assert getattr(manager, "_workspace_create_locks", {}) == {}
