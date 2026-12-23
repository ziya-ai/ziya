"""
Server configs are logged on connect (manager._connect_server, DEBUG) and on
toggle (mcp_routes.toggle_server, INFO).  Both went through no redaction or
an "auth"-only one, so a resolved bearer token, an inline OAuth client
secret, an Authorization header or an API key in env reached the log.
"""

import asyncio


from app.utils.mcp_config_redact import REDACTED, redact_server_config

SECRETS = ("tok-INLINE", "tok-RESOLVED", "sec-OAUTH", "hdr-BEARER", "env-APIKEY")
CFG = {
    "name": "srv", "url": "https://mcp.example.com/mcp", "enabled": True,
    "auth": {"type": "bearer", "token": "tok-INLINE"},
    "auth_token": "tok-RESOLVED",
    "oauth": {"clientId": "public-id", "clientSecret": "sec-OAUTH"},
    "headers": {"Authorization": "Bearer hdr-BEARER"},
    "env": {"API_KEY": "env-APIKEY"},
}


def test_redaction_removes_every_secret_and_keeps_the_rest():
    out = redact_server_config(CFG)
    text = repr(out)
    for s in SECRETS:
        assert s not in text
    assert out["url"] == CFG["url"] and out["name"] == "srv" and out["enabled"] is True
    assert out["env"] == {"API_KEY": REDACTED}
    assert out["headers"] == {"Authorization": REDACTED}
    assert CFG["auth_token"] == "tok-RESOLVED"        # input untouched
    assert redact_server_config(None) is None


class _Recorder:
    """Stands in for the module logger and keeps every message, any level."""

    def __init__(self):
        self.lines = []

    def __getattr__(self, level):
        return lambda msg, *a, **k: self.lines.append(str(msg))


def test_connect_debug_log_carries_no_secret(monkeypatch):
    import app.mcp.manager as manager_mod
    from app.mcp.manager import MCPManager

    class Client:
        server_config = dict(CFG)
        tools = []
        logs = []
        is_connected = False
        startup_failure = None
        preflight_failure = None
        startup_stage = "spawn"

        async def connect(self):
            return False

    rec = _Recorder()
    monkeypatch.setattr(manager_mod, "logger", rec)
    mgr = MCPManager.__new__(MCPManager)
    mgr.server_configs = {"srv": dict(CFG)}
    asyncio.run(mgr._connect_server("srv", Client()))
    text = "\n".join(rec.lines)
    assert "Server config" in text            # the line ran
    for s in SECRETS:
        assert s not in text, s


def test_toggle_route_log_carries_no_secret(monkeypatch):
    import app.routes.mcp_routes as routes

    class Mgr:
        is_initialized = True
        server_configs = {"srv": dict(CFG)}

        async def set_server_enabled(self, name, enabled):
            return {"success": True}

    rec = _Recorder()
    monkeypatch.setattr(routes, "logger", rec)
    monkeypatch.setattr(routes, "get_mcp_manager", lambda: Mgr())
    monkeypatch.setattr(routes, "ziya_env", lambda *a, **k: True)
    out = asyncio.run(routes.toggle_server(routes.ServerToggleRequest(server_name="srv", enabled=False)))
    assert out == {"success": True}
    text = "\n".join(rec.lines)
    assert "Server config for srv" in text and "mcp.example.com" in text
    for s in SECRETS:
        assert s not in text, s
