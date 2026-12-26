"""
GET /api/mcp/status returned the raw server_configs, so the API keys and
tokens in mcp_config.json (server env, auth, headers) were in the response
(audit 2026-12-12, finding H4; confirmed on a live server for BRAVE_API_KEY
and JIRA_TOKEN).  The route runs against a manager holding canary secrets;
the response must carry none of them and still carry the fields the panel
reads (enabled, url, transport, description).
"""
import json

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

SECRETS = ["canary-env-key-1234", "canary-bearer-5678", "canary-header-9012", "canary-oauth-3456"]


class _Manager:
    is_initialized = True
    config_path = "/tmp/mcp_config.json"
    clients: dict = {}

    def __init__(self):
        self.server_configs = {
            "brave": {"command": "npx", "enabled": True, "description": "Brave search",
                      "env": {"BRAVE_API_KEY": SECRETS[0]}},
            "remote": {"url": "https://mcp.example.com/sse", "transport": "sse", "enabled": False,
                       "auth": {"type": "bearer", "token": SECRETS[1]},
                       "headers": {"Authorization": f"Bearer {SECRETS[2]}"},
                       "oauth": {"clientSecret": SECRETS[3]}},
        }

    def get_server_status(self):
        return {}

    def get_config_search_info(self):
        return {"config_path": self.config_path, "config_exists": True, "search_paths": []}

    def get_server_sources(self):
        return {}

    def __getattr__(self, name):          # token-cost helpers the route may call
        return lambda *a, **k: {}


@pytest.fixture
def status(monkeypatch):
    from app.routes import mcp_routes
    monkeypatch.setenv("ZIYA_ENABLE_MCP", "true")
    monkeypatch.setattr(mcp_routes, "get_mcp_manager", lambda: _Manager())
    app = FastAPI()
    app.include_router(mcp_routes.router)
    r = TestClient(app).get("/api/mcp/status")
    assert r.status_code == 200, r.text
    return r.json()


def test_no_configured_secret_is_in_the_response(status):
    body = json.dumps(status)
    assert "server_configs" in status
    for s in SECRETS:
        assert s not in body


def test_the_fields_the_panel_reads_are_kept(status):
    cfg = status["server_configs"]
    assert cfg["brave"]["enabled"] is True and cfg["brave"]["description"] == "Brave search"
    assert list(cfg["brave"]["env"]) == ["BRAVE_API_KEY"]        # names kept, values not
    assert cfg["remote"]["url"] == "https://mcp.example.com/sse"
    assert cfg["remote"]["transport"] == "sse" and cfg["remote"]["enabled"] is False
