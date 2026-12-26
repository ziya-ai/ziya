"""A failed remote connect is one console line, not a traceback.

Seen 2026-12-24 (chorus_mcp): the first connect failed on a TLS handshake and
the retry two seconds later succeeded, but the console showed a 60-line httpx
traceback at ERROR for the attempt that was about to be retried, with an
empty message after the colon (``str(httpx.ConnectError(""))`` is empty).
"""
import asyncio
from unittest.mock import AsyncMock, MagicMock, patch

import httpx
import pytest

from app.mcp.client import MCPClient


def _client():
    return MCPClient({"name": "chorus_mcp", "remote_url": "https://example.invalid/mcp",
                      "transport": "streamable-http"})


def _run(coro):
    return asyncio.new_event_loop().run_until_complete(coro)


def test_the_failure_is_a_warning_that_names_the_exception_type_with_the_traceback_at_debug():
    c = _client()
    fake = MagicMock()
    with patch("app.mcp.client.logger", fake):
        ok = _run(c._remote_connect_failed(httpx.ConnectError(""), None, "chorus_mcp", None))
    assert ok is False and c._remote_retryable is True          # the path under test ran
    (line,) = [str(x.args[0]) for x in fake.warning.call_args_list]
    assert "chorus_mcp" in line and "ConnectError" in line
    assert not line.rstrip().endswith(":")                      # no dangling colon for an empty message
    assert "exc_info" not in fake.warning.call_args.kwargs
    assert not fake.error.called
    assert any(k.kwargs.get("exc_info") for k in fake.debug.call_args_list)
    assert c.logs[-1] == "ERROR: Remote connection failed — ConnectError"


@pytest.mark.parametrize("second,level,word", [(True, "info", "second attempt"), (False, "error", "again")])
def test_the_retry_reports_how_it_ended(second, level, word):
    c = _client()
    c._is_remote = True
    c._remote_retry_delay_s = 0

    async def attempt():
        attempt.n += 1
        if attempt.n == 1:
            c._remote_retryable = True
            return False
        return second
    attempt.n = 0
    c._connect_remote = attempt
    fake = MagicMock()
    with patch("app.mcp.client.logger", fake):
        assert _run(c.connect()) is second
    assert attempt.n == 2
    lines = [str(x.args[0]) for x in getattr(fake, level).call_args_list]
    assert [l for l in lines if "chorus_mcp" in l and word in l], lines
