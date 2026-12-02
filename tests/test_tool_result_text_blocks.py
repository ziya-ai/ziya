"""All text blocks survive dispatch, signing and model-result conversion."""
import asyncio
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest
from pydantic import BaseModel

from app.mcp.enhanced_tools import DirectMCPTool
from app.mcp.tools.base import BaseMCPTool
from app.tool_execution import ToolExecContext, execute_single_tool, _process_result


class ProbeInput(BaseModel):
    pass


@pytest.mark.asyncio
@pytest.mark.parametrize("route", ["builtin", "external"])
@pytest.mark.parametrize("parts", [
    ["summary"],
    ["summary", "data rows", "next cursor: abc"],
    ["", "data rows", ""],
])
async def test_every_text_block_reaches_the_model(tmp_path, monkeypatch, route, parts):
    monkeypatch.setenv("ZIYA_HOME", str(tmp_path / "home"))
    root = tmp_path / "project"
    root.mkdir()
    calls = []

    def response():
        calls.append(True)
        return {"content": [{"type": "text", "text": text} for text in parts]}

    class Probe(BaseMCPTool):
        name: str = "text_blocks_probe"
        description: str = "Return text blocks"
        InputSchema = ProbeInput

        async def execute(self, **kwargs):
            return response()

    manager = MagicMock()
    manager._exceeds_turn_ceiling = lambda *_: False
    manager._is_repetitive_call = lambda *_: False

    async def external(name, args, server_name=None):
        from app.mcp.signing import sign_tool_result
        return sign_tool_result(
            name, args, response(), args.get("conversation_id", "default"),
        )

    manager.call_tool = external
    executor = SimpleNamespace(
        _format_tool_result=lambda name, text, args: text,
        _infer_syntax_hint=lambda name, args: "text",
        _get_tool_header=lambda name, args: name,
    )
    ctx = ToolExecContext(
        tool_id="text-blocks", tool_name="text_blocks_probe",
        actual_tool_name="text_blocks_probe", args={},
        all_tools=[DirectMCPTool(Probe())] if route == "builtin" else [],
        internal_tool_names=set(), mcp_manager=manager,
        project_root=str(root), conversation_id="text-blocks-conversation",
        conversation=[], recent_commands=[],
        inter_tool_delay={"current": 0.0, "min": 0.0, "max": 1,
                          "decay_factor": 0.6, "growth_factor": 2.5,
                          "last_was_throttled": False},
        iteration_start_time=0, track_yield_fn=lambda x: x,
        drain_feedback_fn=lambda: [], executor=executor,
    )

    async def collect():
        return [event async for event in execute_single_tool(ctx)]

    events = await asyncio.wait_for(collect(), 30)
    results = [e for e in events if e.get("type") == "tool_result_for_model"]
    assert calls == [True]
    assert len(results) == 1
    assert results[0]["content"] == "\n".join(parts)


def test_untyped_text_blocks_keep_the_existing_supported_shape():
    result = {"content": [{"text": "first"}, {"text": "second"}]}
    assert _process_result(result, "probe", "probe") == "first\nsecond"
