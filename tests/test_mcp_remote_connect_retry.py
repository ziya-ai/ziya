"""A remote MCP connect is retried once after an undiagnosed failure.

Reported 2026-12-04: chorus_mcp initialized, the tools/list request failed
opening a new TLS connection, and the server stayed disconnected although it
answered the next request.  A diagnosed failure (authentication) is not
retried: the same attempt would fail the same way.

Driven through MCPClient.connect() and the real _connect_remote, with the
failure raised where production builds the HTTP client.
"""
import asyncio

import pytest

from app.mcp.client import MCPClient
from app.plugins import _remote_auth_providers
from app.plugins.interfaces import RemoteAuthError, RemoteAuthProvider

URL = "http://127.0.0.1:8000/mcp"


class _FailingProvider(RemoteAuthProvider):
    provider_id = "retry-probe"
    auth_type = "retry-probe"
    http_libraries = ("httpx", "httpx2")

    def __init__(self, errors):
        self.errors = list(errors)
        self.calls = 0

    async def build_http_client(self, url, server_config, *, headers=None, timeout=None):
        self.calls += 1
        raise self.errors[min(self.calls, len(self.errors)) - 1]


def _connect(monkeypatch, errors):
    provider = _FailingProvider(errors)
    monkeypatch.setitem(_remote_auth_providers, "retry-probe", provider)
    monkeypatch.setattr("app.utils.net_guard.validate_outbound_url", lambda url, **_kw: url)

    async def run():
        client = MCPClient({"name": "probe", "url": URL, "transport": "streamable-http",
                            "auth": {"type": "retry-probe"}})
        client._remote_retry_delay_s = 0
        try:
            return client, await client.connect()
        finally:
            await client.disconnect()

    client, ok = asyncio.run(run())
    return provider, client, ok


def test_undiagnosed_failure_is_attempted_twice_and_no_more(monkeypatch):
    provider, client, ok = _connect(monkeypatch, [OSError("connect failed")])
    assert ok is False
    assert provider.calls == 2
    assert client.startup_failure is None


def test_authentication_failure_is_not_retried(monkeypatch):
    provider, client, ok = _connect(monkeypatch, [RemoteAuthError("session expired")])
    assert ok is False
    assert provider.calls == 1
    assert client.startup_failure["code"] == "remote_auth_failed"


def test_a_diagnosed_failure_on_the_retry_is_reported(monkeypatch):
    provider, client, ok = _connect(
        monkeypatch, [OSError("connect failed"), RemoteAuthError("session expired")])
    assert ok is False and provider.calls == 2
    assert client.startup_failure["code"] == "remote_auth_failed"
