"""Repeated MCP failures retain diagnostics instead of a generic health error."""
from copy import deepcopy
from unittest.mock import AsyncMock

import pytest

from app.mcp.client import MCPClient


def _client(monkeypatch, responses):
    client = MCPClient({"name": "shell", "command": "true", "builtin": True})
    transport = AsyncMock(side_effect=deepcopy(responses))
    monkeypatch.setattr(client, "_send_request", transport)
    return client, transport


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", [
    {"error": True, "message": "BLOCKED: command denied", "code": -32602,
     "policy_block": True},
    {"error": True, "message": "Command timed out; use job_start", "code": -32000},
    {"error": True, "code": -32603,
     "content": [{"type": "text", "text": "Required input file is missing"}]},
])
async def test_repeated_failures_preserve_all_error_fields(monkeypatch, failure):
    client, transport = _client(monkeypatch, [failure] * 5)
    for index in range(5):
        result = await client.call_tool("probe", {"attempt": index})
        # Includes the first two calls as positive controls below the threshold.
        for key, value in failure.items():
            assert result[key] == value
        assert client._consecutive_failures == index + 1
        if index >= 2:
            assert result["consecutive_failures"] == index + 1
        else:
            assert "consecutive_failures" not in result
    assert transport.await_count == 5
    assert transport.await_args.args == (
        "tools/call", {"name": "probe", "arguments": {"attempt": 4}},
    )


@pytest.mark.asyncio
async def test_success_resets_health_after_repeated_failures(monkeypatch):
    failure = {"error": True, "message": "BLOCKED: command denied",
               "code": -32602, "policy_block": True}
    success = {"content": [{"type": "text", "text": "completed"}]}
    client, transport = _client(monkeypatch, [failure] * 3 + [success, failure])
    for _ in range(3):
        await client.call_tool("probe", {})
    assert client._consecutive_failures == 3
    result = await client.call_tool("probe", {})
    assert result["content"] == success["content"]
    assert not result.get("error")
    assert "consecutive_failures" not in result
    assert client._consecutive_failures == 0
    assert client._last_successful_call > 0
    result = await client.call_tool("probe", {})
    assert result == failure
    assert client._consecutive_failures == 1
    assert transport.await_count == 5


@pytest.mark.asyncio
async def test_missing_results_keep_the_generic_fallback(monkeypatch):
    client, transport = _client(monkeypatch, [None] * 3)
    assert await client.call_tool("probe", {}) is None
    assert await client.call_tool("probe", {}) is None
    result = await client.call_tool("probe", {})
    assert result["error"] is True
    assert result["code"] == -32001
    assert "experiencing issues" in result["message"]
    assert result["consecutive_failures"] == 3
    assert client._consecutive_failures == 3
    assert transport.await_count == 3


@pytest.mark.asyncio
async def test_validation_error_still_returns_without_counting_failure(monkeypatch):
    failure = {"error": True, "message": "Parameter validation error", "code": -32602}
    client, transport = _client(monkeypatch, [failure])
    assert await client.call_tool("probe", {}) == failure
    assert client._consecutive_failures == 0
    transport.assert_awaited_once()
