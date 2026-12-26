"""The tool_start event says when the call began (epoch seconds).

The browser shows an elapsed timer on job_wait / shadow_wait blocks
(frontend/src/utils/toolWaitTimer.ts).  Relay frames are replayed verbatim
after a reload, so the start has to be the server's: a start taken from the
browser's clock at receipt restarts the timer at zero on every rejoin.
"""
import time
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from app.tool_execution import ToolExecContext, execute_single_tool

_PATCH_VERIFY = "app.mcp.signing.verify_tool_result"
_PATCH_STRIP = "app.mcp.signing.strip_signature_metadata"
_PATCH_RECORD = "app.server.record_verification_result"
_PATCH_LOG = "app.utils.tool_audit_log.log_tool_execution"
_PATCH_SANITIZE = "app.utils.tool_result_sanitizer.sanitize_for_context"


def _ctx(tool: str) -> ToolExecContext:
    executor = MagicMock()
    executor._get_tool_header.return_value = "Wait"
    executor._infer_syntax_hint.return_value = "json"
    executor._format_tool_result.return_value = "{}"
    mcp = AsyncMock()
    mcp.call_tool.return_value = {"content": [{"type": "text", "text": "{}"}]}
    return ToolExecContext(
        tool_id="toolu_wait", tool_name=f"mcp_{tool}", actual_tool_name=tool,
        args={"job_id": "j1"}, all_tools=[], internal_tool_names=set(),
        mcp_manager=mcp, project_root=None, conversation_id="conv_1",
        conversation=[], recent_commands=[],
        inter_tool_delay={"current": 0.0, "min": 0.0, "decay_factor": 0.9},
        iteration_start_time=0.0, track_yield_fn=lambda x: x,
        drain_feedback_fn=lambda: [], executor=executor,
    )


async def _tool_start(tool: str) -> dict:
    with patch(_PATCH_VERIFY, return_value=(True, None)), \
         patch(_PATCH_STRIP, side_effect=lambda r: r), \
         patch(_PATCH_RECORD), patch(_PATCH_LOG), \
         patch(_PATCH_SANITIZE, side_effect=lambda t, **kw: t):
        async for evt in execute_single_tool(_ctx(tool)):
            if evt.get("type") == "tool_start":
                return evt
    raise AssertionError("no tool_start event was yielded")


@pytest.mark.asyncio
@pytest.mark.parametrize("tool", ["job_wait", "shadow_wait"])
async def test_tool_start_carries_wall_clock_start(tool):
    before = time.time()
    evt = await _tool_start(tool)
    after = time.time()
    # Positive control: the event is the one the browser builds its block from.
    assert evt["tool_id"] == "toolu_wait"
    assert "started_at" in evt, "tool_start has no started_at; the wait timer restarts on rejoin"
    assert isinstance(evt["started_at"], float)
    assert before <= evt["started_at"] <= after


@pytest.mark.asyncio
async def test_started_at_is_epoch_seconds_not_the_relative_timestamp():
    # 'timestamp' is ms since the iteration began, as text; started_at must
    # not be confused with it (the browser multiplies started_at by 1000).
    evt = await _tool_start("job_wait")
    assert evt["timestamp"].endswith("ms")
    assert evt["started_at"] > 1_600_000_000
