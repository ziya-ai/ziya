"""
DNS rebinding: a public page whose name resolves to 127.0.0.1 is same-origin
with Ziya in the browser, so the origin guard admits its requests and its
script reads every response.  Audit H8 read configured MCP secrets from
/api/mcp/status that way, with Host: attacker.example.  The Host header still
names the attacker's site; app/utils/host_guard.py refuses it, for HTTP and
WebSocket alike.

The seam tests use the real app.server.app.  Each refusal is paired with a
control on the same route with a loopback Host, so a guard that refused
everything (or a route that is simply broken) cannot pass.
"""
import pytest
from fastapi.testclient import TestClient
from starlette.websockets import WebSocketDisconnect

from app.utils import host_guard as hg

FOREIGN = "attacker.example:6969"
LOOPBACK = "localhost:6969"


@pytest.fixture(scope="module")
def client():
    from app.server import app
    return TestClient(app)


@pytest.mark.parametrize("host", [
    "localhost:6969", "127.0.0.1:6969", "[::1]:6969", "::1", "LOCALHOST", "localhost.", "127.0.0.1",
])
def test_loopback_names_are_allowed(host):
    assert hg.is_host_allowed(host)


@pytest.mark.parametrize("host", [
    "attacker.example:6969", "attacker.example", "127.0.0.1.attacker.example",
    "localhost.attacker.example:6969", "[::2]:6969", "0.0.0.0:6969", "evil:6969", "",
])
def test_other_names_are_refused(host):
    assert not hg.is_host_allowed(host)


def test_a_request_with_no_host_header_passes():
    assert hg.is_host_allowed(None)


def test_extra_names_come_from_the_environment(monkeypatch):
    monkeypatch.setenv("ZIYA_ALLOWED_HOSTS", "mymac.local, 10.0.0.5:6969")
    assert hg.is_host_allowed("mymac.local:6969")
    assert hg.is_host_allowed("10.0.0.5:6969")
    assert not hg.is_host_allowed(FOREIGN)


def test_star_turns_the_check_off(monkeypatch):
    monkeypatch.setenv("ZIYA_ALLOWED_HOSTS", "*")
    assert hg.is_host_allowed(FOREIGN)


def test_a_rebinding_request_cannot_read_mcp_status(client):
    refused = client.get("/api/mcp/status", headers={"Host": FOREIGN})
    assert refused.status_code == 403
    assert refused.json()["error_type"] == "host_block"
    assert client.get("/api/mcp/status", headers={"Host": LOOPBACK}).status_code == 200


def test_a_rebinding_request_cannot_post_either(client):
    """Host is checked before the origin guard, whatever the method."""
    r = client.post("/api/mcp/status", headers={"Host": FOREIGN})
    assert r.status_code == 403 and r.json()["error_type"] == "host_block"


def test_a_rebinding_websocket_is_refused(client):
    with pytest.raises(WebSocketDisconnect) as exc:
        with client.websocket_connect("/ws/feedback/conv-host-guard", headers={"Host": FOREIGN}):
            pass
    assert exc.value.code == 1008
    # control: the same socket opens with a loopback Host
    with client.websocket_connect("/ws/feedback/conv-host-guard", headers={"Host": LOOPBACK}):
        pass


def test_the_guard_is_mounted_outermost():
    from app.server import app
    assert app.user_middleware[0].cls is hg.HostGuardMiddleware
