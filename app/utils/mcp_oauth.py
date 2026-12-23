"""
OAuth 2.1 sign-in for remote MCP servers (authorization code + PKCE).

The protocol work -- protected-resource and authorization-server discovery,
dynamic client registration, PKCE, state checking, token exchange and
refresh -- is the ``mcp`` SDK's ``OAuthClientProvider``.  This module
supplies what the SDK leaves to the host application:

* where tokens live: one file per server under ``<ziya home>/mcp_oauth/``,
  written through JsonStateStore, so at-rest encryption applies when the
  policy enables it, and bound to the server URL so a token is never sent to
  a different URL that reuses the server's name;
* how the browser comes back: by default Ziya's own
  ``/api/mcp/oauth/callback`` route; a configured loopback ``redirect_uri``
  (or Claude Code's ``callbackPort``) gets a one-shot listener on that port,
  for clients pre-registered with a fixed redirect;
* when a sign-in may happen at all: only after the user asks for one
  (``start_sign_in``).  A connect at startup never waits on a browser.  With
  no usable token it fails at once with ``SignInRequired``, which the client
  reports as ``oauth_sign_in_required``;
* two SDK gaps (mcp 1.26, still present in 2.3): ``_initialize`` restores
  tokens without their expiry or the discovered metadata, so after a restart
  an expired access token was sent as valid and the 401 started a full
  browser sign-in instead of a refresh to the right token endpoint; and a 401
  replaced (1.x) or widened (2.x) the configured scope with the server's.
  ``ZiyaOAuthProvider`` restores both;
* the differences between SDK lines: 2.x takes no ``timeout`` and wants the
  callback as an ``AuthorizationCodeResult`` (``_callback_result``).

An ordinary connect needs no request of its own: a refresh, or a refusal
that calls for a new sign-in, happens on the transport's first request and
is reported by MCPClient._connect_remote.  Only the interactive sign-in
sends one (``probe``).

Accepted configuration (either form):

    "auth":  {"type": "oauth", "client_id": "...", "client_secret_env": "...",
              "scope": "a b", "redirect_uri": "http://localhost:8787/callback",
              "client_metadata_url": "https://..."}
    "oauth": {"clientId": "...", "clientSecret": "...", "scopes": ["a", "b"],
              "callbackPort": 8787, "redirectUri": "...",
              "clientMetadataUrl": "https://..."}

The second is the shape Claude Code and Kiro write; every key is optional,
and an empty block means "discover everything and register dynamically".
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import os
import re
import secrets as _secrets
import time
from dataclasses import dataclass
from html import escape as _html_escape
from pathlib import Path
from typing import Any, Callable, Dict, Optional, Tuple
from urllib.parse import parse_qs, urlparse

from app.utils.logging_utils import logger

CALLBACK_PATH = "/api/mcp/oauth/callback"
# How long a started sign-in waits for the browser to come back.
SIGN_IN_TIMEOUT_S = 300.0
_LOOPBACK_HOSTS = {"localhost", "127.0.0.1", "::1", "[::1]"}


class SignInRequired(Exception):
    """The server needs an interactive OAuth sign-in that nobody started."""


class OAuthConfigError(ValueError):
    """The oauth block cannot work as written (reported, never guessed around)."""


# ---------------------------------------------------------------------------
# Configuration
# ---------------------------------------------------------------------------

@dataclass
class OAuthSettings:
    client_id: Optional[str] = None
    client_secret: Optional[str] = None
    scope: Optional[str] = None
    redirect_uri: Optional[str] = None        # None: Ziya's own callback route
    client_metadata_url: Optional[str] = None


def _pick(src: Dict[str, Any], *names: str) -> Any:
    for n in names:
        v = src.get(n)
        if v not in (None, ""):
            return v
    return None


def oauth_settings(server_config: Dict[str, Any], server_name: str = "") -> Optional[OAuthSettings]:
    """The server's OAuth settings, or None when it is not an OAuth server.

    ``"auth": {"type": "oauth", ...}`` wins; otherwise an ``"oauth"`` block
    (Claude Code / Kiro) is honoured unless ``auth`` names another type.
    Raises OAuthConfigError for a block that cannot work.
    """
    auth = server_config.get("auth")
    src: Optional[Dict[str, Any]] = None
    if isinstance(auth, dict) and auth.get("type") == "oauth":
        src = auth
    elif auth == "oauth":
        src = {}
    elif auth in (None, "") and "oauth" in server_config:
        raw = server_config.get("oauth")
        if raw in (None, True):
            src = {}
        elif isinstance(raw, dict):
            src = raw
        else:
            raise OAuthConfigError(f"'oauth' must be an object, got {type(raw).__name__}")
    if src is None:
        return None

    s = OAuthSettings()
    s.client_id = _pick(src, "client_id", "clientId")
    secret = _pick(src, "client_secret", "clientSecret")
    secret_env = _pick(src, "client_secret_env", "clientSecretEnv")
    if secret:
        logger.warning(
            f"🔒 MCP server '{server_name}': OAuth client secret is set inline in "
            f"the config file (plaintext, not encrypted at rest). Prefer "
            f'"client_secret_env" to reference an environment variable.')
        s.client_secret = str(secret)
    elif secret_env:
        s.client_secret = os.environ.get(str(secret_env)) or None
        if not s.client_secret:
            raise OAuthConfigError(
                f"client_secret_env names ${secret_env}, which is not set in Ziya's environment")
    scope = _pick(src, "scope", "scopes")
    if isinstance(scope, (list, tuple)):
        scope = " ".join(str(x) for x in scope)
    s.scope = scope or None
    s.client_metadata_url = _pick(src, "client_metadata_url", "clientMetadataUrl")

    redirect = _pick(src, "redirect_uri", "redirectUri")
    port = _pick(src, "callback_port", "callbackPort")
    if redirect is None and port is not None:
        try:
            redirect = f"http://localhost:{int(port)}/callback"
        except (TypeError, ValueError):
            raise OAuthConfigError(f"callbackPort must be a port number, got {port!r}")
    if redirect is not None:
        p = urlparse(str(redirect))
        if p.scheme != "http" or (p.hostname or "") not in _LOOPBACK_HOSTS or not p.port:
            raise OAuthConfigError(
                f"redirect_uri {redirect!r} must be http://localhost:<port>/<path>: "
                f"Ziya receives the browser's return on this machine")
        s.redirect_uri = str(redirect)
    return s


def default_redirect_uri() -> str:
    """Ziya's own callback route on the port this server listens on."""
    try:
        from app.config.env_registry import ziya_env
        port = int(ziya_env("ZIYA_PORT"))
    except Exception:  # noqa: BLE001 — registry unavailable in a bare import
        port = int(os.environ.get("ZIYA_PORT") or 6969)
    return f"http://localhost:{port}{CALLBACK_PATH}"


def effective_redirect_uri(settings: OAuthSettings) -> str:
    return settings.redirect_uri or default_redirect_uri()


# ---------------------------------------------------------------------------
# Token storage
# ---------------------------------------------------------------------------

def _store_dir() -> Path:
    from app.utils.paths import get_ziya_home
    return get_ziya_home() / "mcp_oauth"


def _store_path(server_name: str, server_url: str) -> Path:
    slug = re.sub(r"[^A-Za-z0-9_.-]", "_", server_name)[:60] or "server"
    digest = hashlib.sha256(server_url.encode()).hexdigest()[:12]
    return _store_dir() / f"{slug}-{digest}.json"


def _auth_models():
    # Same module on mcp 1.x and 2.x (checked against 1.26 and 2.3).
    from mcp.shared.auth import (OAuthClientInformationFull, OAuthClientMetadata,
                                 OAuthMetadata, OAuthToken, ProtectedResourceMetadata)
    return OAuthClientInformationFull, OAuthClientMetadata, OAuthMetadata, OAuthToken, ProtectedResourceMetadata


def _callback_result(code: str, state: Optional[str], iss: Optional[str]) -> Any:
    """What the SDK's callback_handler must return: a ``(code, state)`` tuple
    on mcp 1.x, an ``AuthorizationCodeResult`` on 2.x.  2.x checks ``iss``
    against the authorization server (RFC 9207), so it is passed through."""
    try:
        from mcp.shared.auth import AuthorizationCodeResult
    except ImportError:
        return code, state
    return AuthorizationCodeResult(code=code, state=state, iss=iss)


class ServerTokenStore:
    """The SDK's TokenStorage, persisted per (server name, server URL)."""

    def __init__(self, server_name: str, server_url: str, settings: OAuthSettings):
        from app.storage.json_state import JsonStateStore
        self.server_name = server_name
        # The client keys on net_guard's (stripped) URL, the sign-in route on
        # the config's: both must name the same file.
        server_url = server_url.strip()
        self.server_url = server_url
        self.settings = settings
        self.redirect_uri = effective_redirect_uri(settings)
        self._store = JsonStateStore(_store_path(server_name, server_url))

    # -- helpers used by Ziya ---------------------------------------------
    def read(self) -> Dict[str, Any]:
        doc = self._store.read()
        return doc if doc.get("server_url") == self.server_url else {}

    def _update(self, **fields: Any) -> None:
        def fn(d: Dict[str, Any]) -> None:
            if d.get("server_url") != self.server_url:
                d.clear()
            d["server_url"] = self.server_url
            d.update(fields)
        self._store.update(fn)

    def has_usable_tokens(self) -> bool:
        """An access token that has not expired, or a refresh token."""
        doc = self.read()
        tok = doc.get("tokens") or {}
        if tok.get("refresh_token"):
            return True
        if not tok.get("access_token"):
            return False
        exp = doc.get("expires_at")
        return exp is None or time.time() < float(exp)

    def expires_at(self) -> Optional[float]:
        exp = self.read().get("expires_at")
        return float(exp) if exp is not None else None

    def save_metadata(self, oauth_metadata: Any, prm: Any) -> None:
        fields = {}
        if oauth_metadata is not None:
            fields["oauth_metadata"] = json.loads(oauth_metadata.model_dump_json(exclude_none=True))
        if prm is not None:
            fields["protected_resource_metadata"] = json.loads(prm.model_dump_json(exclude_none=True))
        if fields:
            self._update(**fields)

    def load_metadata(self) -> Tuple[Any, Any]:
        _, _, OAuthMetadata, _, PRM = _auth_models()
        doc = self.read()
        asm = prm = None
        try:
            if doc.get("oauth_metadata"):
                asm = OAuthMetadata.model_validate(doc["oauth_metadata"])
            if doc.get("protected_resource_metadata"):
                prm = PRM.model_validate(doc["protected_resource_metadata"])
        except Exception as e:  # noqa: BLE001 — stale or foreign document: rediscover
            logger.debug(f"OAuth metadata for {self.server_name} unreadable, rediscovering: {e}")
        return asm, prm

    def clear(self) -> bool:
        p = self._store.path
        try:
            p.unlink()
            return True
        except FileNotFoundError:
            return False

    # -- TokenStorage protocol --------------------------------------------
    async def get_tokens(self):
        _, _, _, OAuthToken, _ = _auth_models()
        tok = self.read().get("tokens")
        return OAuthToken.model_validate(tok) if tok else None

    async def set_tokens(self, tokens) -> None:
        exp = time.time() + tokens.expires_in if tokens.expires_in else None
        self._update(tokens=json.loads(tokens.model_dump_json(exclude_none=True)), expires_at=exp)

    async def get_client_info(self):
        Info, _, _, _, _ = _auth_models()
        if self.settings.client_id:
            # Pre-registered client: never registered dynamically.
            return Info(
                client_id=self.settings.client_id,
                client_secret=self.settings.client_secret,
                redirect_uris=[self.redirect_uri],
                token_endpoint_auth_method="client_secret_post" if self.settings.client_secret else "none",
            )
        info = self.read().get("client_info")
        if not info:
            return None
        # A registration for another redirect (Ziya's port changed) cannot
        # complete a sign-in: register again.
        if self.redirect_uri not in [str(u) for u in (info.get("redirect_uris") or [])]:
            return None
        return Info.model_validate(info)

    async def set_client_info(self, client_info) -> None:
        if self.settings.client_id:
            return
        self._update(client_info=json.loads(client_info.model_dump_json(exclude_none=True)))


def clear_tokens(server_name: str, server_url: str) -> bool:
    """Forget a server's tokens and registration (sign out)."""
    try:
        return ServerTokenStore(server_name, server_url, OAuthSettings()).clear()
    except Exception as e:  # noqa: BLE001
        logger.warning(f"Could not clear OAuth tokens for {server_name}: {e}")
        return False


# ---------------------------------------------------------------------------
# Sign-in broker: pairs an authorization redirect with its browser callback
# ---------------------------------------------------------------------------

@dataclass
class _Flow:
    server_name: str
    state: Optional[str] = None
    authorization_url: Optional[str] = None
    future: Optional[asyncio.Future] = None
    url_ready: Optional[asyncio.Event] = None
    error: Optional[str] = None
    iss: Optional[str] = None
    done: bool = False


class SignInBroker:
    def __init__(self) -> None:
        self._flows: Dict[str, _Flow] = {}          # server -> armed flow
        self._by_state: Dict[str, _Flow] = {}

    def arm(self, server_name: str) -> _Flow:
        flow = _Flow(server_name=server_name, url_ready=asyncio.Event())
        old = self._flows.get(server_name)
        if old and old.future and not old.future.done():
            old.future.set_exception(SignInRequired("superseded by a new sign-in"))
        self._flows[server_name] = flow
        return flow

    def disarm(self, server_name: str) -> None:
        flow = self._flows.pop(server_name, None)
        if flow and flow.state:
            self._by_state.pop(flow.state, None)

    def is_armed(self, server_name: str) -> bool:
        return server_name in self._flows

    def flow(self, server_name: str) -> Optional[_Flow]:
        return self._flows.get(server_name)

    def redirect_handler(self, server_name: str) -> Callable[[str], Any]:
        async def handler(authorization_url: str) -> None:
            flow = self._flows.get(server_name)
            if flow is None:
                raise SignInRequired(f"'{server_name}' needs an OAuth sign-in")
            state = (parse_qs(urlparse(authorization_url).query).get("state") or [None])[0]
            if not state:
                raise SignInRequired("authorization URL carries no state")
            flow.state = state
            flow.authorization_url = authorization_url
            flow.future = asyncio.get_running_loop().create_future()
            self._by_state[state] = flow
            flow.url_ready.set()
        return handler

    def callback_handler(self, server_name: str) -> Callable[[], Any]:
        async def handler() -> Any:
            flow = self._flows.get(server_name)
            if flow is None or flow.future is None:
                raise SignInRequired(f"no sign-in in progress for '{server_name}'")
            code = await asyncio.wait_for(flow.future, timeout=SIGN_IN_TIMEOUT_S)
            return _callback_result(code, flow.state, flow.iss)
        return handler

    def complete(self, state: Optional[str], code: Optional[str], error: Optional[str] = None,
                 iss: Optional[str] = None) -> Optional[str]:
        """Deliver a browser callback.  Returns the server name it completed, or None."""
        flow = self._by_state.pop(state or "", None)
        if flow is None or flow.future is None or flow.future.done():
            return None
        flow.iss = iss
        loop = flow.future.get_loop()
        if error or not code:
            flow.error = error or "no authorization code returned"
            exc = SignInRequired(f"authorization server returned: {flow.error}")
            loop.call_soon_threadsafe(_set_exc, flow.future, exc)
        else:
            loop.call_soon_threadsafe(_set_result, flow.future, code)
        return flow.server_name


def _set_result(fut: asyncio.Future, value: Any) -> None:
    if not fut.done():
        fut.set_result(value)


def _set_exc(fut: asyncio.Future, exc: BaseException) -> None:
    if not fut.done():
        fut.set_exception(exc)


broker = SignInBroker()


# ---------------------------------------------------------------------------
# The provider
# ---------------------------------------------------------------------------

def _provider_class():
    from mcp.client.auth import OAuthClientProvider

    class ZiyaOAuthProvider(OAuthClientProvider):
        """OAuthClientProvider with the restart and scope gaps closed."""

        def __init__(self, *a: Any, ziya_store: ServerTokenStore, configured_scope: Optional[str], **kw: Any):
            super().__init__(*a, **kw)
            self._ziya_store = ziya_store
            self._configured_scope = configured_scope

        async def _initialize(self) -> None:
            await super()._initialize()
            ctx = self.context
            ctx.token_expiry_time = self._ziya_store.expires_at()
            asm, prm = self._ziya_store.load_metadata()
            if asm is not None and ctx.oauth_metadata is None:
                ctx.oauth_metadata = asm
            if prm is not None and ctx.protected_resource_metadata is None:
                ctx.protected_resource_metadata = prm
                ctx.auth_server_url = str(prm.authorization_servers[0])

        async def _perform_authorization_code_grant(self):
            ctx = self.context
            if self._configured_scope:
                ctx.client_metadata.scope = self._configured_scope
            # Discovery has run by now; keep it for refreshes after a restart.
            self._ziya_store.save_metadata(ctx.oauth_metadata, ctx.protected_resource_metadata)
            return await super()._perform_authorization_code_grant()

    return ZiyaOAuthProvider


def build_auth(server_name: str, server_url: str, settings: OAuthSettings, *, interactive: bool):
    """An httpx Auth for this server.

    Non-interactive (every ordinary connect) raises SignInRequired up front
    when there is no token to use or refresh, so nothing is sent, and the
    provider's redirect handler raises it if a refresh fails mid-connect.
    """
    store = ServerTokenStore(server_name, server_url, settings)
    if not interactive and not store.has_usable_tokens():
        raise SignInRequired(f"'{server_name}' has no OAuth token yet")
    _, OAuthClientMetadata, _, _, _ = _auth_models()
    metadata = OAuthClientMetadata(
        client_name="Ziya",
        redirect_uris=[store.redirect_uri],
        grant_types=["authorization_code", "refresh_token"],
        response_types=["code"],
        token_endpoint_auth_method="client_secret_post" if settings.client_secret else "none",
        scope=settings.scope,
    )
    cls = _provider_class()
    kw: Dict[str, Any] = {}
    # mcp 1.x takes a flow timeout; 2.x dropped the argument (the callback
    # handler's own wait_for bounds the sign-in on both).
    import inspect
    from mcp.client.auth import OAuthClientProvider
    if "timeout" in inspect.signature(OAuthClientProvider.__init__).parameters:
        kw["timeout"] = SIGN_IN_TIMEOUT_S
    return cls(
        server_url=server_url,
        client_metadata=metadata,
        storage=store,
        redirect_handler=broker.redirect_handler(server_name),
        callback_handler=broker.callback_handler(server_name),
        client_metadata_url=settings.client_metadata_url,
        ziya_store=store,
        configured_scope=settings.scope,
        **kw,
    )


def guard_hook(source: str):
    """httpx request hook: every URL the auth flow reaches (metadata,
    registration and token endpoints come from the remote server's own
    metadata) passes the same SSRF policy as the server URL."""
    async def hook(request) -> None:
        from app.utils import net_guard
        net_guard.validate_outbound_url(str(request.url), source=source)
    return hook


# ---------------------------------------------------------------------------
# Interactive sign-in
# ---------------------------------------------------------------------------

_INIT_BODY = {
    "jsonrpc": "2.0", "id": 0, "method": "initialize",
    "params": {"protocolVersion": "2025-06-18", "capabilities": {},
               "clientInfo": {"name": "ziya-oauth-probe", "version": "1"}},
}


async def probe(client: Any, url: str, transport: str) -> None:
    """Send one request through an OAuth-authenticated client, so that a 401
    runs the provider's flow (discovery, registration, browser, tokens).

    Used by the interactive sign-in only; an ordinary connect lets the
    transport's own first request do this.  The probe leaves nothing behind
    on the server: a streamable-HTTP session it was given is ended with
    DELETE, and an SSE stream is closed as soon as its status is read.
    Raises SignInRequired when no usable token results.
    """
    headers = {"Accept": "application/json, text/event-stream", "MCP-Protocol-Version": "2025-06-18"}
    if transport == "sse":
        async with client.stream("GET", url, headers={"Accept": "text/event-stream"}) as resp:
            status = resp.status_code
    else:
        resp = await client.post(url, json=_INIT_BODY, headers=headers)
        status = resp.status_code
        session_id = resp.headers.get("mcp-session-id")
        if session_id and status < 400:
            try:
                await client.delete(url, headers={**headers, "Mcp-Session-Id": session_id})
            except Exception as e:  # noqa: BLE001 — best effort; the server expires it anyway
                logger.debug(f"Ending the OAuth probe's MCP session failed: {e}")
    if status in (401, 403):
        raise SignInRequired(f"server still refused the token (HTTP {status})")


async def _drive_auth_flow(server_name: str, url: str, transport: str, settings: OAuthSettings,
                           client_factory: Optional[Callable[..., Any]] = None) -> None:
    """Send one request through an interactive provider so a 401 runs the flow."""
    from app.utils import mcp_sdk_compat as compat
    auth = build_auth(server_name, url, settings, interactive=True)
    make = client_factory or compat.make_http_client
    client = make(timeout=compat.make_timeout(30, read=SIGN_IN_TIMEOUT_S + 30), auth=auth,
                  event_hooks={"request": [guard_hook(f"mcp-oauth:{server_name}")]})
    try:
        await probe(client, url, transport)
    finally:
        await client.aclose()


async def run_sign_in(server_name: str, server_config: Dict[str, Any],
                      on_success: Optional[Callable[[], Any]] = None,
                      client_factory: Optional[Callable[..., Any]] = None) -> None:
    """The background half of a sign-in: wait for the callback, store the
    tokens, then ``on_success`` (the route reconnects the server)."""
    flow = broker.flow(server_name)
    listener = None
    try:
        settings = oauth_settings(server_config, server_name) or OAuthSettings()
        if settings.redirect_uri:
            listener = await _LoopbackListener.start(settings.redirect_uri)
        await _drive_auth_flow(server_name, server_config["url"],
                               server_config.get("transport", "streamable-http"),
                               settings, client_factory=client_factory)
        if flow:
            flow.done = True
        logger.info(f"OAuth sign-in for MCP server '{server_name}' completed")
        if on_success:
            await on_success()
    except BaseException as e:  # noqa: BLE001 — recorded for the route, never raised into the loop
        if flow:
            flow.error = flow.error or _describe(e)
            flow.done = True
        logger.warning(f"OAuth sign-in for MCP server '{server_name}' failed: {_describe(e)}")
        if flow and flow.url_ready:
            flow.url_ready.set()
        if isinstance(e, (KeyboardInterrupt, SystemExit, asyncio.CancelledError)):
            raise
    finally:
        if listener:
            listener.close()
        broker.disarm(server_name)


def _describe(e: BaseException) -> str:
    if isinstance(e, asyncio.TimeoutError):
        return f"no browser sign-in within {int(SIGN_IN_TIMEOUT_S)} s"
    inner = getattr(e, "exceptions", None)
    if inner:
        return _describe(inner[0])
    return str(e) or type(e).__name__


_tasks: set = set()


async def start_sign_in(server_name: str, server_config: Dict[str, Any],
                        on_success: Optional[Callable[[], Any]] = None,
                        wait_s: float = 30.0,
                        client_factory: Optional[Callable[..., Any]] = None) -> Dict[str, Any]:
    """Begin a sign-in and return as soon as the browser has somewhere to go.

    ``{"status": "redirect", "authorization_url": ...}``: open it;
    ``{"status": "connected"}``: a stored token or a refresh was enough;
    ``{"status": "error", "message": ...}``.
    """
    flow = broker.arm(server_name)
    task = asyncio.create_task(run_sign_in(server_name, server_config, on_success, client_factory))
    _tasks.add(task)
    task.add_done_callback(_tasks.discard)
    ready = asyncio.create_task(flow.url_ready.wait())
    try:
        await asyncio.wait({ready, task}, timeout=wait_s, return_when=asyncio.FIRST_COMPLETED)
    finally:
        ready.cancel()
    if flow.authorization_url and not flow.error:
        return {"status": "redirect", "authorization_url": flow.authorization_url}
    if flow.error:
        return {"status": "error", "message": flow.error}
    if task.done():
        return {"status": "connected"}
    return {"status": "error", "message": f"the authorization server did not respond within {int(wait_s)} s"}


# ---------------------------------------------------------------------------
# Browser-facing pieces
# ---------------------------------------------------------------------------

def callback_page(ok: bool, server_name: Optional[str], message: str = "") -> str:
    title = "Signed in" if ok else "Sign-in failed"
    body = (f"Ziya is connecting to <b>{_html_escape(server_name or 'the server')}</b>. "
            f"You can close this tab." if ok else _html_escape(message or "Unknown or expired sign-in."))
    return (f"<!doctype html><meta charset=utf-8><title>{title}</title>"
            f"<body style='font-family:system-ui;margin:3em'><h2>{title}</h2><p>{body}</p>")


def handle_callback(query: Dict[str, str]) -> Tuple[bool, str]:
    """Deliver ``code``/``state``/``error`` to the waiting flow.  Returns (ok, html)."""
    error = query.get("error")
    if error and query.get("error_description"):
        error = f"{error}: {query['error_description']}"
    server = broker.complete(query.get("state"), query.get("code"), error, query.get("iss"))
    if server is None:
        return False, callback_page(False, None, "This sign-in link is unknown or has already been used. "
                                                 "Start the sign-in again from Ziya's MCP panel.")
    if error:
        return False, callback_page(False, server, f"The authorization server refused the sign-in: {error}")
    return True, callback_page(True, server)


class _LoopbackListener:
    """One-shot HTTP listener for a configured loopback redirect_uri."""

    def __init__(self, server: asyncio.base_events.Server, path: str):
        self._server = server
        self._path = path

    @classmethod
    async def start(cls, redirect_uri: str) -> "_LoopbackListener":
        p = urlparse(redirect_uri)
        path = p.path or "/"

        async def on_conn(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
            try:
                line = (await asyncio.wait_for(reader.readline(), 10)).decode("latin-1")
                while (await asyncio.wait_for(reader.readline(), 10)) not in (b"\r\n", b"\n", b""):
                    pass
                parts = line.split(" ")
                target = urlparse(parts[1]) if len(parts) > 1 else urlparse("/")
                if parts[0] != "GET" or target.path != path:
                    status, html = "404 Not Found", callback_page(False, None, "Not the sign-in callback.")
                else:
                    q = {k: v[0] for k, v in parse_qs(target.query).items()}
                    ok, html = handle_callback(q)
                    status = "200 OK" if ok else "400 Bad Request"
                data = html.encode()
                writer.write(f"HTTP/1.1 {status}\r\nContent-Type: text/html; charset=utf-8\r\n"
                             f"Content-Length: {len(data)}\r\nConnection: close\r\n\r\n".encode() + data)
                await writer.drain()
            except Exception as e:  # noqa: BLE001 — a stray connection must not end the flow
                logger.debug(f"OAuth loopback listener: {e}")
            finally:
                writer.close()

        host = "127.0.0.1" if p.hostname in ("localhost", "127.0.0.1") else "::1"
        try:
            server = await asyncio.start_server(on_conn, host=host, port=p.port)
        except OSError as e:
            raise SignInRequired(f"cannot listen on {redirect_uri} for the sign-in callback: {e}")
        return cls(server, path)

    def close(self) -> None:
        self._server.close()


def is_sign_in_required(exc: BaseException) -> bool:
    """True when ``exc`` is, wraps or groups a SignInRequired (the transport
    re-raises a failed auth flow inside an anyio ExceptionGroup)."""
    seen = set()
    stack = [exc]
    while stack:
        e = stack.pop()
        if e is None or id(e) in seen:
            continue
        seen.add(id(e))
        if isinstance(e, SignInRequired):
            return True
        stack.extend(getattr(e, "exceptions", ()) or ())
        stack.extend([e.__cause__, e.__context__])
    return False


def sign_in_failure(server_name: str, detail: str) -> Dict[str, Any]:
    """The startup_failure record for a server waiting on a sign-in."""
    return {
        "code": "oauth_sign_in_required",
        "summary": f"Sign in to {server_name}",
        "detail": (f"{detail}. The server uses OAuth; Ziya does not open a browser "
                   f"on its own, so it was not connected."),
        "hint": f"Open MCP servers (Bench ▸ \"logs, permissions, reauthorize\" on the "
                f"{server_name} card, or the MCP servers panel), expand {server_name}, "
                f"click Sign in on its Logs tab and approve access in the browser tab "
                f"that opens.",
    }


def new_state() -> str:  # exposed for tests
    return _secrets.token_urlsafe(16)
