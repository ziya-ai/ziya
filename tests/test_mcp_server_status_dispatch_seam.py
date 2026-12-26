"""mcp_server_status reaches its builtin through the tool executor.

Seen 2026-12-24: every call returned the literal text ``None``.  The tool's
own unit tests passed, because they call ``execute()`` directly.  On the real
path the executor strips a leading ``mcp_`` from the name the model called
(``_normalize_tool_name``), so ``mcp_server_status`` became ``server_status``,
no builtin has that name, the call went to ``MCPManager.call_tool`` as an
external tool, nothing serves it, and ``None`` was rendered as the result.

The seam asserted here is the dispatch: the name the model calls, normalized
as the turn loop normalizes it, must run the builtin.
"""
import asyncio
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from app.mcp.enhanced_tools import DirectMCPTool
from app.mcp.tools.mcp_diagnostics import McpServerStatusTool
from app.streaming_tool_executor import StreamingToolExecutor
from app.tool_execution import ToolExecContext, execute_single_tool


def _ctx(tool_name, all_tools, manager):
    executor = SimpleNamespace(
        _format_tool_result=lambda name, text, a: text,
        _infer_syntax_hint=lambda name, a: "json",
        _get_tool_header=lambda name, a: name,
    )
    return ToolExecContext(
        tool_id="tc-status", tool_name=tool_name,
        # exactly what app/agents/turn_loop/stream.py passes
        actual_tool_name=StreamingToolExecutor._normalize_tool_name(tool_name),
        args={}, all_tools=all_tools, internal_tool_names=set(), mcp_manager=manager,
        project_root=None, conversation_id="conv-status", conversation=[], recent_commands=[],
        inter_tool_delay={'current': 0.0, 'min': 0.0, 'max': 1, 'decay_factor': 0.6,
                          'growth_factor': 2.5, 'last_was_throttled': False},
        iteration_start_time=0, track_yield_fn=lambda x: x,
        drain_feedback_fn=lambda: [], executor=executor,
    )


def _manager(call_tool_result=None):
    manager = MagicMock()
    manager._exceeds_turn_ceiling = lambda *_: False
    manager._is_repetitive_call = lambda *_: False
    manager.call_tool = AsyncMock(return_value=call_tool_result)
    manager.clients = {}
    return manager


async def _model_text(ctx) -> str:
    events = []

    async def pull():
        async for ev in execute_single_tool(ctx):
            events.append(ev)
    await asyncio.wait_for(pull(), 30)
    model = [e for e in events if e.get("type") == "tool_result_for_model"]
    assert model, f"no tool_result_for_model event: {[e.get('type') for e in events]}"
    return json.dumps(model[-1])


def test_the_premise_normalization_strips_the_tools_own_prefix():
    assert McpServerStatusTool().name == "mcp_server_status"
    assert StreamingToolExecutor._normalize_tool_name("mcp_server_status") == "server_status"


@pytest.mark.asyncio
async def test_the_builtin_runs_and_its_report_reaches_the_model(monkeypatch):
    import app.mcp.manager as mm
    live = SimpleNamespace(
        is_initialized=True,
        server_configs={"fetch": {}},
        clients={"fetch": SimpleNamespace(is_connected=True, startup_stage="ready", logs=["INFO: up"],
                                          preflight_failure=None, startup_failure=None,
                                          tools=[1], resources=[], prompts=[])},
        _quarantined_servers={"fetch"},
    )
    monkeypatch.setattr(mm, "get_mcp_manager", lambda: live)
    manager = _manager()
    text = await _model_text(_ctx("mcp_server_status", [DirectMCPTool(McpServerStatusTool())], manager))
    assert "startup_stage" in text and "fetch" in text and "quarantined" in text
    manager.call_tool.assert_not_called()          # it did not go looking for an external tool


@pytest.mark.asyncio
async def test_an_external_tool_called_with_the_prefix_still_goes_to_its_server():
    # Control: the prefix is kept only when a builtin carries it in its own name.
    manager = _manager({"error": True, "message": "from the external server"})
    text = await _model_text(_ctx("mcp_get_current_time", [DirectMCPTool(McpServerStatusTool())], manager))
    assert manager.call_tool.await_args.args[0] == "get_current_time"
    assert "from the external server" in text


@pytest.mark.asyncio
async def test_a_tool_no_server_has_is_an_error_not_the_text_none():
    manager = _manager(None)                        # call_tool's documented "not found"
    text = await _model_text(_ctx("mcp_no_such_tool", [], manager))
    assert "not found" in text.lower() and "no_such_tool" in text
