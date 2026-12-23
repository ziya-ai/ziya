"""
The OAuth seam inside MCPClient._connect_remote and the config validator.

Same in-process authorization server and protected FastMCP server as
tests/test_mcp_oauth_e2e.py; here the connect goes through MCPClient, the
way every configured server is started.  The client builds its HTTP client
with mcp_sdk_compat.make_http_client, which is wrapped to route to the
in-process app (all other arguments, the OAuth auth included, untouched).
"""

import asyncio
import time

import pytest

from app.mcp.client import MCPClient
from app.mcp.config_validation import validate_server_entry
from app.utils import mcp_oauth as mo
from app.utils import mcp_sdk_compat as compat
from tests.test_mcp_oauth_e2e import URL, AuthServer, build_app, _sign_in

# Runs under mcp 1.x and 2.x (see tests/test_mcp_oauth_e2e.py for the 2.x command).

CFG = {"name": "srv", "url": URL, "type": "http", "oauth": {}}


@pytest.fixture
def env(monkeypatch, tmp_path):
    monkeypatch.setenv("ZIYA_HOME", str(tmp_path))
    monkeypatch.setenv("ZIYA_PORT", "7123")
    monkeypatch.setattr("app.utils.net_guard.validate_outbound_url", lambda url, **_kw: url)
    mo.broker._flows.clear()
    mo.broker._by_state.clear()
    auth = AuthServer()
    srv, app = build_app(auth)
    real = compat.make_http_client
    built = []

    def make(**kw):
        h = compat.http_module()
        c = real(**kw)
        c._transport = h.ASGITransport(app=app)       # route to the in-process app
        built.append(kw)
        return c
    monkeypatch.setattr(compat, "make_http_client", make)

    def factory(**kw):
        return make(**kw)
    return auth, srv, factory, built


def _run(srv, coro_fn):
    async def outer():
        async with srv.session_manager.run():
            return await coro_fn()
    return asyncio.run(outer())


def test_connect_before_sign_in_reports_sign_in_required_and_sends_nothing(env):
    auth, srv, _f, built = env
    client = MCPClient(dict(CFG))

    async def go():
        try:
            return await client.connect()
        finally:
            await client.disconnect()
    assert _run(srv, go) is False
    assert client.startup_failure["code"] == "oauth_sign_in_required", client.startup_failure
    assert auth.calls == [] and built == []


def test_connect_after_sign_in_uses_stored_token(env):
    auth, srv, factory, built = env
    client = MCPClient(dict(CFG))

    async def go():
        await _sign_in(auth, factory, CFG)
        try:
            ok = await client.connect()
            return ok, [t.name for t in client.tools], client.startup_stage
        finally:
            await client.disconnect()
    ok, tools, stage = _run(srv, go)
    assert ok is True, client.logs
    assert tools == ["whoami"]
    # The MCP panel's Sign in button polls for this stage.
    assert stage == "ready"
    assert client.startup_failure is None
    # The connect's own client carried the OAuth auth and the URL guard.
    assert any(type(kw.get("auth")).__name__ == "ZiyaOAuthProvider" and kw.get("event_hooks")
               for kw in built)


def test_revoked_refresh_reports_sign_in_required_without_retry(env):
    auth, srv, factory, _ = env
    client = MCPClient(dict(CFG))

    async def go():
        await _sign_in(auth, factory, CFG)
        mo.ServerTokenStore("srv", URL, mo.oauth_settings(CFG))._update(expires_at=time.time() - 5)
        auth.valid_refresh.clear()
        auth.calls.clear()
        try:
            return await asyncio.wait_for(client.connect(), 30)
        finally:
            await client.disconnect()
    assert _run(srv, go) is False
    assert client.startup_failure["code"] == "oauth_sign_in_required", client.startup_failure
    refreshes = [f for _m, p, f in auth.calls if p == "/as/token" and f.get("grant_type") == "refresh_token"]
    assert len(refreshes) == 1          # no second attempt
    assert client._remote_retryable is False


def _restart_manager(server_configs):
    """An MCPManager with just what _restart_server_locked touches; the
    connect is left to the test so it can run inside the in-process app."""
    from app.mcp.manager import MCPManager
    mgr = MCPManager.__new__(MCPManager)
    mgr.server_configs = server_configs
    mgr.clients = {}
    mgr.workspace_scoped_clients = {}
    mgr._workspace_instance_last_used = {}
    mgr._failed_servers = {}
    mgr._reconnection_attempts = {}
    mgr._reconnection_failures = {}
    mgr.builtin_server_definitions = {}
    mgr.invalidate_tools_cache = lambda: None
    seen = []

    async def connect_server(name, client):
        seen.append(client)
        return await client.connect()
    mgr._connect_server = connect_server
    return mgr, seen


def test_restart_after_sign_in_finds_the_tokens(env):
    """Reported 2026-12-18 (#ziya-interest, awsscm-townsend): the sign-in's
    reconnect and Reload Config go through restart_server, which built the
    client from the raw config.  A config entry has no "name" (the key is
    the name), so the client fell back to the URL as its name, looked for
    tokens under that, found none and reported "Sign in" again after every
    successful sign-in.  Only an explicit "name" in the entry worked."""
    auth, srv, factory, _ = env
    entry = {"url": URL, "transport": "streamable-http", "oauth": {}}     # no "name"
    mgr, seen = _restart_manager({"srv": dict(entry)})

    async def go():
        await _sign_in(auth, factory, {**entry, "name": "srv"})
        try:
            return await mgr._restart_server_locked("srv")
        finally:
            for c in seen:
                await c.disconnect()
    ok = _run(srv, go)
    assert seen, "restart did not build a client"
    assert seen[0].server_config.get("name") == "srv"
    assert ok is True, (seen[0].startup_failure, seen[0].logs)
    assert seen[0].startup_stage == "ready"


def test_restart_resolves_bearer_token(monkeypatch):
    """Same restart path, bearer servers: auth.token_env was resolved only
    at startup, so a restarted bearer server connected with no token."""
    monkeypatch.setenv("SRV_BEARER", "tok-123")
    mgr, seen = _restart_manager({"srv": {"url": URL, "auth": {"type": "bearer", "token_env": "SRV_BEARER"}}})

    async def no_connect(name, client):
        seen.append(client)
        return False
    mgr._connect_server = no_connect
    asyncio.run(mgr._restart_server_locked("srv"))
    assert seen[0].server_config.get("auth_token") == "tok-123"
    assert seen[0].server_config.get("name") == "srv"
    assert "auth_token" not in mgr.server_configs["srv"]       # the stored config is untouched


def test_invalid_oauth_block_is_a_startup_failure(env):
    _auth, srv, _f, _b = env
    client = MCPClient({**CFG, "oauth": {"redirectUri": "https://example.com/cb"}})

    async def go():
        try:
            return await client.connect()
        finally:
            await client.disconnect()
    assert _run(srv, go) is False
    assert client.startup_failure["code"] == "oauth_config_invalid"


def test_validator_accepts_claude_code_stanza_and_flags_unusable_oauth():
    ok = {"type": "http", "url": "https://mcp.example.com/mcp",
          "oauth": {"clientId": "abc", "callbackPort": 8787}}
    assert validate_server_entry("x", ok) == []
    bad = {"url": "https://mcp.example.com/mcp", "oauth": {"redirectUri": "https://example.com/cb"}}
    codes = [f["code"] for f in validate_server_entry("x", bad)]
    assert codes == ["oauth_config_invalid"]
