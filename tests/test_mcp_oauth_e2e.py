"""
End to end: OAuth sign-in for a remote MCP server, against an in-process
authorization server and an OAuth-protected FastMCP server, through the
installed SDK's real OAuthClientProvider and StreamableHTTP transport.

The only thing simulated is the browser: the test reads the authorization
URL the flow produced, "approves" it, and delivers the code to the callback
handler exactly as Ziya's /api/mcp/oauth/callback route does.
"""

import asyncio
import base64
import hashlib
import json
import socket
import time
from urllib.parse import parse_qs, urlencode, urlparse

import pytest

from app.utils import mcp_oauth as mo
from app.utils import mcp_sdk_compat as compat

BASE = "http://127.0.0.1:8000"
URL = f"{BASE}/mcp"


# Run under both SDK lines:
#   python -m pytest tests/test_mcp_oauth_e2e.py tests/test_mcp_oauth_client.py
#   PYTHONPATH=<dir with mcp 2.x>:. python -m pytest tests/test_mcp_oauth_e2e.py tests/test_mcp_oauth_client.py


# ---------------------------------------------------------------------------
# The servers
# ---------------------------------------------------------------------------

class AuthServer:
    """Authorization server + protected-resource metadata, recording every call."""

    def __init__(self, expires_in=3600, scopes_supported=("read", "write")):
        self.expires_in = expires_in
        self.scopes_supported = list(scopes_supported)
        self.calls = []            # (method, path, form)
        self.challenges = {}       # code -> code_challenge
        self.valid_access = set()
        self.valid_refresh = set()
        self.registered = []
        self.n = 0
        self.token_endpoint = f"{BASE}/as/token"

    async def __call__(self, scope, receive, send):
        path = scope["path"]
        body = b""
        while True:
            msg = await receive()
            body += msg.get("body", b"")
            if not msg.get("more_body"):
                break
        form = {k: v[0] for k, v in parse_qs(body.decode()).items()} if body and b"=" in body and not body.startswith(b"{") else {}
        self.calls.append((scope["method"], path, form))

        def respond(status, obj, headers=()):
            return status, json.dumps(obj).encode(), [(b"content-type", b"application/json"), *headers]

        if path.startswith("/.well-known/oauth-protected-resource"):
            r = respond(200, {"resource": URL, "authorization_servers": [f"{BASE}/as"],
                              "scopes_supported": self.scopes_supported})
        elif path in ("/.well-known/oauth-authorization-server/as", "/.well-known/openid-configuration/as"):
            r = respond(200, {
                "issuer": f"{BASE}/as",
                "authorization_endpoint": f"{BASE}/as/authorize",
                "token_endpoint": self.token_endpoint,
                "registration_endpoint": f"{BASE}/as/register",
                "response_types_supported": ["code"],
                "grant_types_supported": ["authorization_code", "refresh_token"],
                "code_challenge_methods_supported": ["S256"],
                "token_endpoint_auth_methods_supported": ["none", "client_secret_post"],
            })
        elif path == "/as/register":
            meta = json.loads(body)
            self.registered.append(meta)
            r = respond(201, {**meta, "client_id": f"dyn-{len(self.registered)}"})
        elif path == "/as/token":
            r = self._token(form, respond)
        else:
            r = respond(404, {"error": "not_found"})
        status, data, headers = r
        await send({"type": "http.response.start", "status": status, "headers": headers})
        await send({"type": "http.response.body", "body": data})

    def _issue(self, respond):
        self.n += 1
        at, rt = f"at-{self.n}", f"rt-{self.n}"
        self.valid_access.add(at)
        self.valid_refresh.add(rt)
        return respond(200, {"access_token": at, "token_type": "bearer",
                             "expires_in": self.expires_in, "refresh_token": rt})

    def _token(self, form, respond):
        if form.get("grant_type") == "authorization_code":
            challenge = self.challenges.pop(form.get("code"), None)
            verifier = form.get("code_verifier", "")
            calc = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).decode().rstrip("=")
            if challenge is None or calc != challenge:
                return respond(400, {"error": "invalid_grant"})
            return self._issue(respond)
        if form.get("grant_type") == "refresh_token":
            if form.get("refresh_token") not in self.valid_refresh:
                return respond(400, {"error": "invalid_grant"})
            self.valid_refresh.discard(form["refresh_token"])
            return self._issue(respond)
        return respond(400, {"error": "unsupported_grant_type"})

    def approve(self, authorization_url):
        """The browser: user approves; returns the callback query."""
        q = {k: v[0] for k, v in parse_qs(urlparse(authorization_url).query).items()}
        code = f"code-{len(self.challenges) + self.n}"
        self.challenges[code] = q["code_challenge"]
        return {"code": code, "state": q["state"]}, q


def build_app(auth: AuthServer):
    if compat.sdk_major() == 2:
        from mcp.server.mcpserver import MCPServer
        srv = MCPServer("oauth-e2e")
    else:
        from mcp.server.fastmcp import FastMCP
        srv = FastMCP("oauth-e2e", json_response=True, stateless_http=True)

    @srv.tool()
    def whoami() -> str:
        return "ok"

    mcp_app = (srv.streamable_http_app(json_response=True, stateless_http=True)
               if compat.sdk_major() == 2 else srv.streamable_http_app())

    async def app(scope, receive, send):
        if scope["type"] == "http" and scope["path"] == "/mcp":
            hdrs = dict(scope["headers"])
            tok = hdrs.get(b"authorization", b"").decode().removeprefix("Bearer ")
            if tok not in auth.valid_access:
                auth.calls.append((scope["method"], "/mcp", {"denied": tok}))
                await send({"type": "http.response.start", "status": 401, "headers": [
                    (b"www-authenticate",
                     f'Bearer resource_metadata="{BASE}/.well-known/oauth-protected-resource"'.encode())]})
                await send({"type": "http.response.body", "body": b""})
                return
            return await mcp_app(scope, receive, send)
        return await auth(scope, receive, send)
    return srv, app


@pytest.fixture
def env(monkeypatch, tmp_path):
    monkeypatch.setenv("ZIYA_HOME", str(tmp_path))
    monkeypatch.setenv("ZIYA_PORT", "7123")
    monkeypatch.setattr("app.utils.net_guard.validate_outbound_url", lambda url, **_kw: url)
    mo.broker._flows.clear()
    mo.broker._by_state.clear()
    auth = AuthServer()
    srv, app = build_app(auth)

    def factory(**kw):
        h = compat.http_module()
        return h.AsyncClient(transport=h.ASGITransport(app=app), **kw)
    return auth, srv, app, factory, tmp_path


async def _list_tools(app, auth_obj):
    """A non-interactive connect over the real transport, as MCPClient does."""
    from mcp.client.session import ClientSession
    from mcp.client.streamable_http import streamable_http_client
    h = compat.http_module()
    client = h.AsyncClient(transport=h.ASGITransport(app=app), auth=auth_obj)
    async with client:
        async with streamable_http_client(URL, http_client=client) as (r, w, *_):
            async with ClientSession(r, w) as s:
                await s.initialize()
                return [t.name for t in (await s.list_tools()).tools]


async def _sign_in(auth, factory, cfg, browser=True):
    done = asyncio.Event()

    async def on_success():
        done.set()
    res = await mo.start_sign_in("srv", cfg, on_success=on_success, client_factory=factory)
    assert res["status"] == "redirect", res
    query, auth_q = auth.approve(res["authorization_url"])
    if browser:
        ok, html = mo.handle_callback(query)
        assert ok, html
        await asyncio.wait_for(done.wait(), 10)
    return res, auth_q


CFG = {"url": URL, "transport": "streamable-http", "oauth": {}}


# ---------------------------------------------------------------------------
# Tests
# ---------------------------------------------------------------------------

def test_sign_in_registers_stores_tokens_then_plain_connect_works(env):
    auth, srv, app, factory, home = env

    async def run():
        async with srv.session_manager.run():
            res, q = await _sign_in(auth, factory, CFG)
            assert q["redirect_uri"] == "http://localhost:7123/api/mcp/oauth/callback"
            assert q["code_challenge_method"] == "S256"
            assert auth.registered and auth.registered[0]["redirect_uris"] == [q["redirect_uri"]]
            # Ordinary connect: no browser, tokens from disk.
            a = mo.build_auth("srv", URL, mo.oauth_settings(CFG), interactive=False)
            return await _list_tools(app, a)
    assert asyncio.run(run()) == ["whoami"]
    files = list((home / "mcp_oauth").glob("*.json"))     # plus a .lock sidecar
    assert len(files) == 1 and files[0].name.startswith("srv-")
    assert oct(files[0].stat().st_mode & 0o777) == "0o600"


def test_after_restart_expired_token_is_refreshed_at_discovered_endpoint(env):
    auth, srv, app, factory, home = env
    # The token endpoint is not <base>/token, so a refresh that forgot the
    # discovered metadata would 404 there.
    async def run():
        async with srv.session_manager.run():
            await _sign_in(auth, factory, CFG)
            store = mo.ServerTokenStore("srv", URL, mo.oauth_settings(CFG))
            store._update(expires_at=time.time() - 5)          # expired since
            auth.calls.clear()
            a = mo.build_auth("srv", URL, mo.oauth_settings(CFG), interactive=False)  # fresh process
            tools = await _list_tools(app, a)
            return tools, store
    tools, store = asyncio.run(run())
    assert tools == ["whoami"]
    grants = [(p, f.get("grant_type")) for _m, p, f in auth.calls if p.startswith("/as/token")]
    assert grants == [("/as/token", "refresh_token")], auth.calls
    assert not any(p == "/token" for _m, p, _f in auth.calls)
    assert store.read()["tokens"]["access_token"] == "at-2"


def test_no_token_fails_fast_without_network(env):
    auth, *_ = env
    with pytest.raises(mo.SignInRequired):
        mo.build_auth("srv", URL, mo.oauth_settings(CFG), interactive=False)
    assert auth.calls == []


def test_refresh_rejected_mid_connect_fails_promptly_with_sign_in_required(env):
    auth, srv, app, factory, home = env

    async def run():
        async with srv.session_manager.run():
            await _sign_in(auth, factory, CFG)
            mo.ServerTokenStore("srv", URL, mo.oauth_settings(CFG))._update(expires_at=time.time() - 5)
            auth.valid_refresh.clear()                     # revoked
            a = mo.build_auth("srv", URL, mo.oauth_settings(CFG), interactive=False)
            return await asyncio.wait_for(_list_tools(app, a), 20)
    with pytest.raises(BaseException) as ei:
        asyncio.run(run())
    assert "SignInRequired" in repr(ei.value) or _contains(ei.value, mo.SignInRequired), repr(ei.value)


def _contains(exc, typ):
    if isinstance(exc, typ):
        return True
    return any(_contains(e, typ) for e in getattr(exc, "exceptions", ()) or ()) or (
        exc.__cause__ is not None and _contains(exc.__cause__, typ))


def test_configured_scope_survives_server_advertised_scopes(env):
    auth, srv, app, factory, _ = env
    cfg = {**CFG, "oauth": {"scopes": ["read"]}}

    async def run():
        async with srv.session_manager.run():
            _, q = await _sign_in(auth, factory, cfg)
            return q
    assert asyncio.run(run())["scope"] == "read"


def test_preregistered_client_skips_registration_and_sends_secret(env, monkeypatch):
    auth, srv, app, factory, _ = env
    monkeypatch.setenv("SRV_SECRET", "s3cret")
    cfg = {**CFG, "oauth": None, "auth": {"type": "oauth", "client_id": "fixed",
                                          "client_secret_env": "SRV_SECRET"}}

    async def run():
        async with srv.session_manager.run():
            return await _sign_in(auth, factory, cfg)
    _, q = asyncio.run(run())
    assert q["client_id"] == "fixed"
    assert auth.registered == []
    tok = [f for _m, p, f in auth.calls if p == "/as/token"][0]
    assert tok["client_secret"] == "s3cret"


def test_port_change_registers_again(env, monkeypatch):
    auth, srv, app, factory, _ = env

    async def run():
        async with srv.session_manager.run():
            await _sign_in(auth, factory, CFG)
            # Valid tokens keep working across a port change (no sign-in needed):
            monkeypatch.setenv("ZIYA_PORT", "7999")
            res = await mo.start_sign_in("srv", CFG, client_factory=factory)
            assert res == {"status": "connected"}
            # Once a sign-in is needed, the old registration's redirect is stale.
            mo.ServerTokenStore("srv", URL, mo.oauth_settings(CFG))._update(tokens=None, expires_at=None)
            _, q = await _sign_in(auth, factory, CFG)
            return q
    q = asyncio.run(run())
    assert len(auth.registered) == 2
    assert q["redirect_uri"].startswith("http://localhost:7999/")


def test_unknown_state_and_denied_sign_in(env):
    auth, srv, app, factory, _ = env
    ok, html = mo.handle_callback({"state": "nope", "code": "x"})
    assert not ok and "unknown" in html

    async def run():
        async with srv.session_manager.run():
            res, _ = await _sign_in(auth, factory, CFG, browser=False)
            state = parse_qs(urlparse(res["authorization_url"]).query)["state"][0]
            ok, html = mo.handle_callback({"state": state, "error": "access_denied"})
            for _ in range(100):
                if not mo.broker.is_armed("srv"):
                    break
                await asyncio.sleep(0.05)
            return ok, html
    ok, html = asyncio.run(run())
    assert not ok and "access_denied" in html
    assert not mo.broker.is_armed("srv")


def test_outbound_guard_applies_to_metadata_urls(env, monkeypatch):
    auth, srv, app, factory, _ = env
    auth.token_endpoint = "http://169.254.169.254/latest/meta-data/"
    monkeypatch.undo()          # real net_guard (and env) for this test
    monkeypatch.setenv("ZIYA_HOME", str(env[4]))
    from app.utils import net_guard
    seen = []
    real = net_guard.validate_outbound_url

    def guard(url, **kw):
        seen.append(url)
        if url.startswith(BASE):
            return url          # the in-process server
        return real(url, **kw)
    monkeypatch.setattr(net_guard, "validate_outbound_url", guard)

    async def run():
        async with srv.session_manager.run():
            res = await mo.start_sign_in("srv", CFG, client_factory=factory)
            query, _ = auth.approve(res["authorization_url"])
            mo.handle_callback(query)
            for _ in range(100):
                if not mo.broker.is_armed("srv"):
                    break
                await asyncio.sleep(0.05)
    asyncio.run(run())
    assert any(u.startswith("http://169.254.169.254") for u in seen)
    assert not [f for _m, p, f in auth.calls if p == "/as/token"]   # never reached anywhere
    assert not mo.ServerTokenStore("srv", URL, mo.oauth_settings(CFG)).has_usable_tokens()


def test_configured_loopback_redirect_gets_its_own_listener(env):
    auth, srv, app, factory, _ = env
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    cfg = {**CFG, "oauth": {"callbackPort": port}}

    async def run():
        async with srv.session_manager.run():
            done = asyncio.Event()

            async def ok():
                done.set()
            res = await mo.start_sign_in("srv", cfg, on_success=ok, client_factory=factory)
            query, q = auth.approve(res["authorization_url"])
            assert q["redirect_uri"] == f"http://localhost:{port}/callback"
            import httpx
            async with httpx.AsyncClient() as c:      # the real browser hop, over a socket
                r = await c.get(f"http://127.0.0.1:{port}/callback?{urlencode(query)}")
            await asyncio.wait_for(done.wait(), 10)
            return r
    r = asyncio.run(run())
    assert r.status_code == 200 and "Signed in" in r.text


@pytest.mark.parametrize("cfg,expect", [
    ({"oauth": {"clientId": "c", "callbackPort": 8787}}, ("c", "http://localhost:8787/callback", None)),
    ({"oauth": {"clientId": "k", "redirectUri": "http://localhost:7778/oauth/callback", "scopes": ["a", "b"]}},
     ("k", "http://localhost:7778/oauth/callback", "a b")),
    ({"auth": {"type": "oauth", "scope": "x"}}, (None, None, "x")),
    ({"auth": "oauth"}, (None, None, None)),
])
def test_config_forms(cfg, expect):
    s = mo.oauth_settings(cfg)
    assert (s.client_id, s.redirect_uri, s.scope) == expect


def test_config_not_oauth_and_errors(monkeypatch):
    assert mo.oauth_settings({"auth": {"type": "bearer", "token_env": "X"}}) is None
    assert mo.oauth_settings({"auth": {"type": "bearer"}, "oauth": {"clientId": "c"}}) is None
    assert mo.oauth_settings({"url": URL}) is None
    with pytest.raises(mo.OAuthConfigError, match="localhost"):
        mo.oauth_settings({"oauth": {"redirectUri": "https://example.com/cb"}})
    monkeypatch.delenv("NOPE_SECRET", raising=False)
    with pytest.raises(mo.OAuthConfigError, match="NOPE_SECRET"):
        mo.oauth_settings({"oauth": {"clientSecretEnv": "NOPE_SECRET"}})


def test_sign_in_probe_ends_the_session_it_was_given(env):
    """A stateful streamable-HTTP server hands the probe's initialize a
    session; the probe must end it (DELETE) instead of leaving it open."""
    auth, srv, app, _factory, _ = env
    deletes = []

    async def stateful(scope, receive, send):
        if scope["type"] == "http" and scope["path"] == "/mcp" and scope["method"] == "DELETE":
            hdrs = dict(scope["headers"])
            deletes.append((hdrs.get(b"mcp-session-id"), hdrs.get(b"authorization", b"").startswith(b"Bearer ")))
            await send({"type": "http.response.start", "status": 200, "headers": []})
            await send({"type": "http.response.body", "body": b""})
            return

        async def send_with_session(msg):
            if msg["type"] == "http.response.start" and msg["status"] == 200 and scope["path"] == "/mcp":
                msg = {**msg, "headers": [*msg.get("headers", []), (b"mcp-session-id", b"sess-1")]}
            await send(msg)
        await app(scope, receive, send_with_session)

    def factory(**kw):
        h = compat.http_module()
        return h.AsyncClient(transport=h.ASGITransport(app=stateful), **kw)

    async def run():
        async with srv.session_manager.run():
            await _sign_in(auth, factory, CFG)
    asyncio.run(run())
    assert deletes == [(b"sess-1", True)]


def test_tokens_bound_to_server_url(env):
    _auth, _srv, _app, _f, _ = env
    s = mo.oauth_settings(CFG)
    a = mo.ServerTokenStore("srv", URL, s)
    asyncio.run(a.set_tokens(mo._auth_models()[3](access_token="t", refresh_token="r")))
    assert a.has_usable_tokens()
    assert not mo.ServerTokenStore("srv", "https://other.example/mcp", s).has_usable_tokens()
    assert mo.clear_tokens("srv", URL) is True
    assert not a.has_usable_tokens()
