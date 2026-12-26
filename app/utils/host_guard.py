"""Refuse requests whose Host header names another site (DNS rebinding).

A page on attacker.example can make its own name resolve to 127.0.0.1.  The
browser then treats Ziya as same-origin with that page, so the origin guard
admits its requests and its script reads every GET response, including
/api/mcp/status (audit 2026-12-12, finding H8).  The Host header still names
attacker.example, so a server answers only to the names it is reached by:
the loopback names, plus ``ZIYA_ALLOWED_HOSTS`` (comma-separated).  ``*``
turns the check off.  ``ziya --host <addr>`` adds that address, and a
wildcard bind (``0.0.0.0``) turns the check off, since the names a client on
the network will use are not known (app/main.py).

Pure ASGI, so WebSocket upgrades are covered too: BaseHTTPMiddleware only
sees the http scope.  A request with no Host header passes; browsers always
send one, so its absence is not a rebinding signal.
"""
import os
from typing import Optional, Set

from starlette.responses import JSONResponse
from starlette.websockets import WebSocketClose

from app.utils.logging_utils import logger

LOOPBACK_HOSTS = frozenset({"localhost", "127.0.0.1", "::1"})
ALLOWED_HOSTS_ENV = "ZIYA_ALLOWED_HOSTS"


def host_name(value: str) -> str:
    """The name part of a Host header value, lower-cased, without the port."""
    v = value.strip().lower()
    if v.startswith("["):
        end = v.find("]")
        name = v[1:end] if end != -1 else v[1:]
    elif v.count(":") == 1:
        name = v.split(":", 1)[0]
    else:
        name = v                      # a bare IPv6 address, or no port
    return name.rstrip(".")


def allowed_hosts() -> Optional[Set[str]]:
    """The names this server answers to; None when the check is off."""
    extra = {host_name(h) for h in os.environ.get(ALLOWED_HOSTS_ENV, "").split(",") if h.strip()}
    if "*" in extra:
        return None
    return set(LOOPBACK_HOSTS) | extra


def is_host_allowed(host: Optional[str]) -> bool:
    if host is None:
        return True
    allowed = allowed_hosts()
    return allowed is None or host_name(host) in allowed


class HostGuardMiddleware:
    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope.get("type") in ("http", "websocket"):
            host = None
            for key, value in scope.get("headers") or ():
                if key == b"host":
                    host = value.decode("latin-1")
                    break
            if not is_host_allowed(host):
                logger.warning(f"🔒 HOST_GUARD: refused {scope['type']} {scope.get('path')} "
                               f"for Host {host!r}")
                if scope["type"] == "http":
                    await JSONResponse(
                        {"error": "Host not allowed", "error_type": "host_block",
                         "message": (f"This server answers to loopback names only. To reach it as "
                                     f"{host_name(host)!r}, add that name to {ALLOWED_HOSTS_ENV}.")},
                        status_code=403)(scope, receive, send)
                else:
                    await WebSocketClose(code=1008)(scope, receive, send)
                return
        await self.app(scope, receive, send)
