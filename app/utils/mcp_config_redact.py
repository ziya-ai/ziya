"""
A loggable copy of an MCP server config.

Server configs come verbatim from mcp_config.json plus what the manager adds
to them, so they can carry credentials in several places: an inline bearer
token (``auth.token``), the resolved token (``auth_token``), an inline OAuth
client secret (``oauth.clientSecret``), an ``Authorization`` header, and API
keys passed to a stdio server through ``env``.  Logging the raw dict writes
them to every captured log (CWE-532).
"""

from typing import Any, Dict, Optional

REDACTED = "<redacted>"

# Whole value replaced: anything below these keys may be a credential.
_SECRET_KEYS = frozenset({"auth", "oauth", "auth_token", "token", "client_secret", "clientSecret"})
# Names kept, values replaced: the names help debugging, the values may not be logged.
_SECRET_VALUE_MAPS = frozenset({"env", "headers"})


def redact_server_config(config: Optional[Dict[str, Any]]) -> Optional[Dict[str, Any]]:
    """A shallow copy of ``config`` with every credential-bearing value replaced."""
    if not isinstance(config, dict):
        return config
    out: Dict[str, Any] = {}
    for key, value in config.items():
        if key in _SECRET_KEYS:
            out[key] = REDACTED
        elif key in _SECRET_VALUE_MAPS and isinstance(value, dict):
            out[key] = {k: REDACTED for k in value}
        else:
            out[key] = value
    return out
