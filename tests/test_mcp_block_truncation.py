"""MCP block limits must remain visible after client/result conversion."""
from copy import deepcopy
from unittest.mock import AsyncMock

import pytest

from app.mcp.client import MCPClient
from app.mcp.response_validator import MAX_CONTENT_BLOCKS, validate_response
from app.tool_execution import _process_result


@pytest.mark.parametrize("count", [0, 1, MAX_CONTENT_BLOCKS])
def test_responses_within_limit_are_unchanged(count):
    blocks = [{"type": "text", "text": f"ROW_{i}"} for i in range(count)]
    result = validate_response({"content": deepcopy(blocks)})
    assert result["content"] == blocks


def test_truncation_preserves_prefix_and_is_idempotent():
    total = MAX_CONTENT_BLOCKS + 10
    blocks = [{"type": "text", "text": f"ROW_{i}"} for i in range(total)]
    result = validate_response({"content": deepcopy(blocks)})
    assert len(result["content"]) == MAX_CONTENT_BLOCKS
    assert result["content"][1:] == blocks[:MAX_CONTENT_BLOCKS - 1]
    notice = result["content"][0]["text"]
    assert f"of {total} content blocks" in notice
    assert "omitted 11" in notice
    assert "incomplete" in notice
    before = deepcopy(result)
    assert validate_response(result) == before


@pytest.mark.asyncio
@pytest.mark.parametrize("mixed", [False, True])
async def test_notice_reaches_model_conversion_through_real_client(tmp_path, monkeypatch, mixed):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("ZIYA_HOME", str(tmp_path / "home"))
    total = MAX_CONTENT_BLOCKS + 1
    blocks = [{"type": "text", "text": f"ROW_{i}"} for i in range(total)]
    if mixed:
        blocks[0] = {
            "type": "resource",
            "resource": {"uri": "file:///example", "text": "resource body"},
        }
    client = MCPClient({"name": "probe", "command": "unused"})
    transport = AsyncMock(return_value={"content": deepcopy(blocks)})
    monkeypatch.setattr(client, "_send_request", transport)
    result = await client.call_tool("probe", {})
    transport.assert_awaited_once_with(
        "tools/call", {"name": "probe", "arguments": {}},
    )
    assert not result.get("error"), result
    assert len(result["content"]) == MAX_CONTENT_BLOCKS
    assert result["content"][1:] == blocks[:MAX_CONTENT_BLOCKS - 1]
    text = _process_result(result, "probe", "probe")
    assert isinstance(text, str)
    assert text.startswith("[MCP response truncated:")
    assert "omitted 2" in text and "incomplete" in text
    if not mixed:
        assert "ROW_0" in text
        assert f"ROW_{MAX_CONTENT_BLOCKS - 2}" in text
    assert f"ROW_{MAX_CONTENT_BLOCKS - 1}" not in text
    assert f"ROW_{MAX_CONTENT_BLOCKS}" not in text
