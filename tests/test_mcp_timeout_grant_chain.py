"""Shell task defaults must survive both MCP waiting layers."""
import asyncio
from copy import deepcopy
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from app.mcp.manager import MCPManager
from .test_mcp_client_timeout import _make_client, _ok, _shutdown


@pytest.mark.asyncio
@pytest.mark.parametrize("name,arguments,default,expected", [
    ("run_shell_command", {"_task_scope": {"shell_timeout_secs": 1200}},
     30, [1215, 1210]),
    ("run_shell_command", {"_task_scope": {"shell_timeout_secs": "1200"}},
     30, [1215, 1210]),
    ("run_shell_command", {"timeout": None, "_task_scope": {"shell_timeout_secs": 1200}},
     30, [1215, 1210]),
    ("run_shell_command", {"timeout": 5, "_task_scope": {"shell_timeout_secs": 1200}},
     30, [120, 30]),
    ("run_shell_command", {"_task_scope": {"shell_timeout_secs": -1}},
     30, [120, 40]),
    ("run_shell_command", {"_task_scope": {"shell_timeout_secs": "invalid"}},
     30, [120, 40]),
    ("run_shell_command", {"_task_scope": None}, 30, [120, 40]),
    ("other", {"_task_scope": {"shell_timeout_secs": 1200}}, 30, [120, 40]),
    ("other", {}, 180, [195, 190]),
    ("other", {}, None, [120, 30]),
])
async def test_manager_and_client_use_the_same_tool_deadline(
    tmp_path, monkeypatch, name, arguments, default, expected,
):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("ZIYA_HOME", str(tmp_path / "home"))
    sent = []

    def respond(request, stdout):
        sent.append(request)
        stdout.feed_line(_ok(request["id"]))

    client, _ = _make_client(respond)
    client.tools = [SimpleNamespace(
        name=name, inputSchema={"properties": {"timeout": {"default": default}}},
    )]
    manager = MCPManager.__new__(MCPManager)
    manager.tool_timeout = 120
    before = deepcopy(arguments)
    deadlines = []
    real_wait = asyncio.wait_for

    async def capture(awaitable, timeout=None):
        deadlines.append(timeout)
        return await real_wait(awaitable, timeout=timeout)

    try:
        with patch("asyncio.wait_for", side_effect=capture):
            result = await manager._call_tool_with_timeout(client, name, arguments)
    finally:
        await _shutdown(client)
    assert result["content"][0]["text"] == "ok"
    assert len(sent) == 1 and sent[0]["params"]["name"] == name
    assert arguments == before
    assert deadlines == expected
