"""Explicit stops are audited without claiming an external operation ended."""
import asyncio
import json
from unittest.mock import AsyncMock, Mock

import pytest

from app.utils import tool_audit_log as audit
from .test_tool_audit_correlation import log_dir, rows
from .test_tool_execution import _make_ctx, _collect_events


@pytest.mark.asyncio
@pytest.mark.parametrize("midflight", [False, True])
@pytest.mark.parametrize("logging_fails", [False, True])
@pytest.mark.parametrize("feedback", [
    {"type": "interrupt", "message": "PRIVATE_STOP_DETAIL"},
    {"type": "tool_feedback", "message": "please stop now"},
])
async def test_explicit_stop_records_once(
    log_dir, tmp_path, monkeypatch, midflight, logging_fails, feedback,
):
    pending = [] if midflight else [feedback]
    cancelled = asyncio.Event()
    manager = AsyncMock()

    async def waiting_tool(*args, **kwargs):
        pending.append(feedback)
        try:
            await asyncio.Future()
        finally:
            cancelled.set()

    manager.call_tool.side_effect = waiting_tool
    if logging_fails:
        monkeypatch.setattr(
            audit, "log_tool_execution", Mock(side_effect=OSError("audit unavailable")),
        )
    ctx = _make_ctx(
        project_root=str(tmp_path), mcp_manager=manager,
        drain_feedback_fn=lambda: [] if midflight else pending,
        peek_feedback_fn=lambda: pending,
    )
    events = await asyncio.wait_for(_collect_events(ctx), 5)
    assert ctx.should_stop_stream
    assert sum(e["type"] == "stream_end" for e in events) == 1
    assert not any(e["type"] in ("_tool_result", "tool_result_for_model") for e in events)
    assert manager.call_tool.await_count == int(midflight)
    if midflight:
        await asyncio.wait_for(cancelled.wait(), 1)
    if logging_fails:
        assert rows(log_dir) == []
    else:
        (row,) = rows(log_dir)
        assert row["status"] == "stopped"
        assert row["tool_use_id"] == ctx.tool_id
        assert row["conversation_id"] == ctx.conversation_id
        assert row["verified"] is None
        assert feedback["message"] not in json.dumps(row)
        if midflight:
            assert row["error"] == "user stop while awaiting tool; execution outcome unknown"
            assert row["ms"] >= 0
        else:
            assert row["error"] == "user stop before dispatch"
            assert row["ms"] == 0


@pytest.mark.asyncio
async def test_stop_after_completed_tool_keeps_its_execution_outcome(log_dir, tmp_path, monkeypatch):
    monkeypatch.setattr("app.mcp.signing.verify_tool_result", lambda *a: (True, None))
    monkeypatch.setattr("app.mcp.signing.strip_signature_metadata", lambda result: result)
    manager = AsyncMock()
    manager.call_tool.return_value = {"content": [{"type": "text", "text": "completed"}]}
    batches = iter([[], [{"type": "interrupt"}]])
    ctx = _make_ctx(project_root=str(tmp_path), mcp_manager=manager,
                    drain_feedback_fn=lambda: next(batches, []))
    events = await _collect_events(ctx)
    manager.call_tool.assert_awaited_once()
    assert ctx.should_stop_stream and any(e["type"] == "stream_end" for e in events)
    (row,) = rows(log_dir)
    assert row["status"] == "ok" and row["tool_use_id"] == ctx.tool_id
