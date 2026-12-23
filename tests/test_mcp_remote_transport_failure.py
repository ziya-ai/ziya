"""
A remote MCP server that fails inside the SDK transport's task group.

The transport runs its HTTP work in a background task.  When that task
raises (an HTTP 500, a 401 the client cannot answer), anyio cancels the
host task, and ``session.initialize()`` raised a bare ``CancelledError``.
That is a BaseException, so ``_connect_remote``'s ``except Exception`` let
it out of ``connect()`` with the transport's exit stack still entered: the
caller saw a cancellation nobody asked for, and the half-open cancel scopes
broke the event loop's next scope exit ("Attempted to exit a cancel scope
that isn't the current task's current cancel scope").

Also asserted: a cancellation that really comes from the caller (here a
``wait_for`` timeout on a server that never answers) still propagates.
"""

import asyncio

import pytest

from app.mcp.client import MCPClient
from app.plugins import _remote_auth_providers
from app.plugins.interfaces import RemoteAuthProvider
from app.utils import mcp_sdk_compat as compat

URL = "http://127.0.0.1:8000/mcp"


class _Provider(RemoteAuthProvider):
    provider_id = auth_type = "asgi-failure"
    http_libraries = ("httpx", "httpx2")

    def __init__(self, app):
        self.app = app

    async def build_http_client(self, url, server_config, *, headers=None, timeout=None):
        h = compat.http_module()
        return h.AsyncClient(transport=h.ASGITransport(app=self.app),
                             headers=headers or {}, timeout=timeout)


def _app(status=None, hang=None):
    async def app(scope, receive, send):
        if scope["type"] != "http":
            return
        while True:
            msg = await receive()
            if not msg.get("more_body"):
                break
        if hang is not None:
            await hang.wait()
        await send({"type": "http.response.start", "status": status,
                    "headers": [(b"content-type", b"text/plain")]})
        await send({"type": "http.response.body", "body": b"nope"})
    return app


@pytest.fixture
def install(monkeypatch):
    monkeypatch.setattr("app.utils.net_guard.validate_outbound_url", lambda url, **_kw: url)

    def go(app):
        monkeypatch.setitem(_remote_auth_providers, "asgi-failure", _Provider(app))
        c = MCPClient({"name": "fail", "url": URL, "transport": "streamable-http",
                       "auth": {"type": "asgi-failure"}})
        c._remote_retry_delay_s = 0
        return c
    return go


@pytest.mark.parametrize("status", [500, 401])
def test_failure_in_transport_task_is_a_failed_connect(install, status):
    client = install(_app(status))

    async def run():
        try:
            ok = await asyncio.wait_for(client.connect(), 20)
        finally:
            await client.disconnect()
        # The loop is still usable: a fresh cancel scope enters and exits.
        await asyncio.sleep(0)
        return ok
    assert asyncio.run(run()) is False
    assert client.is_connected is False
    assert client._sdk_exit_stack is None or not client.is_connected
    assert any("Remote connection failed" in line for line in client.logs), client.logs
    # The log names the real cause, not "CancelledError".  On 1.x that is
    # the transport task's HTTPStatusError; 2.x reports the failed request
    # as MCPError("Server returned an error response"), without the status.
    assert not any("CancelledError" in line for line in client.logs), client.logs
    if compat.sdk_major() == 1:
        assert any(str(status) in line for line in client.logs), client.logs


def test_caller_cancellation_still_propagates(install):
    hang = asyncio.Event()
    client = install(_app(200, hang=hang))

    async def run():
        try:
            await asyncio.wait_for(client.connect(), 0.5)
        finally:
            hang.set()
            await client.disconnect()
    with pytest.raises((asyncio.TimeoutError, TimeoutError)):
        asyncio.run(run())
