"""Audit correlation survives dispatch and preserves legacy log fields."""
import asyncio
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from app.utils import tool_audit_log as audit
from .test_tool_execution import _make_ctx, _collect_events


@pytest.fixture
def log_dir(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("ZIYA_HOME", str(tmp_path / "home"))
    directory = tmp_path / "audit"
    directory.mkdir()
    monkeypatch.setattr(audit, "_LOG_DIR", directory)
    monkeypatch.setattr(audit, "_DISABLED", False)
    return directory


def rows(directory):
    # Entries logged on the event loop are written by the audit writer thread.
    assert audit.flush()
    return [
        json.loads(line)
        for path in directory.glob("tool_audit_*.jsonl")
        for line in path.read_text().splitlines()
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize("failed", [False, True])
async def test_executor_writes_authoritative_correlation_ids(log_dir, tmp_path, monkeypatch, failed):
    monkeypatch.setattr("app.mcp.signing.verify_tool_result", lambda *a: (True, None))
    monkeypatch.setattr("app.mcp.signing.strip_signature_metadata", lambda result: result)
    payload = ({"error": True, "message": "probe failure"} if failed else
               {"content": [{"type": "text", "text": "probe success"}]})
    manager = AsyncMock()
    manager.call_tool.return_value = payload
    executor = SimpleNamespace(
        _get_tool_header=lambda *a: "probe",
        _infer_syntax_hint=lambda *a: "text",
        _format_tool_result=lambda name, text, args: text,
    )
    conversations = ["same-prefix-first-conversation", "same-prefix-second-conversation"]
    for index, cid in enumerate(conversations):
        ctx = _make_ctx(
            tool_id=f"invocation-{index}", conversation_id=cid,
            project_root=str(tmp_path), mcp_manager=manager, executor=executor,
            args={"conversation_id": "not-authoritative", "tool_use_id": "not-authoritative"},
        )
        events = await _collect_events(ctx)
        result = next(e for e in events if e["type"] == "tool_result_for_model")
        assert ("probe failure" if failed else "probe success") in result["content"]
    recorded = rows(log_dir)
    assert manager.call_tool.await_count == 2 and len(recorded) == 2
    assert [r["conversation_id"] for r in recorded] == conversations
    assert [r["tool_use_id"] for r in recorded] == ["invocation-0", "invocation-1"]
    assert all(r["conv"] == conversations[0][:12] for r in recorded)
    assert all(r["status"] == ("error" if failed else "ok") for r in recorded)


@pytest.mark.asyncio
@pytest.mark.parametrize("logging_fails", [False, True])
async def test_feedback_skip_records_once_without_logging_feedback(
    log_dir, tmp_path, monkeypatch, logging_fails,
):
    from unittest.mock import Mock

    feedback = ["PRIVATE_FEEDBACK_ONE", "PRIVATE_FEEDBACK_TWO"]
    pending = [{"type": "tool_feedback", "message": text} for text in feedback]
    hook = AsyncMock()
    monkeypatch.setattr("app.utils.lifecycle_hooks.before_tool", hook)
    if logging_fails:
        monkeypatch.setattr(audit, "log_tool_execution",
                            Mock(side_effect=OSError("audit unavailable")))
    manager = AsyncMock()
    ctx = _make_ctx(
        project_root=str(tmp_path), mcp_manager=manager,
        drain_feedback_fn=lambda: pending,
    )
    events = await _collect_events(ctx)
    manager.call_tool.assert_not_awaited()
    hook.assert_not_awaited()
    assert ctx.feedback_received and not ctx.should_stop_stream
    assert ctx.deferred_feedback == feedback
    # Staged, not delivered: the executor acks when it injects the text.
    assert [e for e in events if e["type"] == "feedback_delivered"] == []
    assert [i["message"] for i in ctx.deferred_feedback_items] == feedback
    results = [e for e in events if e["type"] == "_tool_result"]
    assert len(results) == 1
    assert results[0]["tool_id"] == ctx.tool_id
    assert "Tool execution skipped" in results[0]["result"]
    if logging_fails:
        assert rows(log_dir) == []
    else:
        (row,) = rows(log_dir)
        assert row["status"] == "skipped"
        assert row["error"] == "pre-execution user feedback"
        assert row["conversation_id"] == ctx.conversation_id
        assert row["tool_use_id"] == ctx.tool_id
        assert row["verified"] is None and row["ms"] == 0
        assert all(text not in json.dumps(row) for text in feedback)


def test_legacy_callers_need_not_supply_invocation_id(log_dir):
    audit.log_tool_execution("legacy", {}, conversation_id="legacy-conversation")
    (row,) = rows(log_dir)
    assert row["conversation_id"] == "legacy-conversation"
    assert row["conv"] == "legacy-conversation"[:12]
    assert row["tool_use_id"] is None


@pytest.mark.asyncio
@pytest.mark.parametrize("mode,category", [
    ("hook", "pre_tool hook veto"),
    ("agent", "agent rule refusal"),
    ("consent", "consent not approved"),
    ("gate_error", "approval check failed closed"),
])
@pytest.mark.parametrize("logging_fails", [False, True])
async def test_early_refusal_is_audited_without_dispatch(
    log_dir, tmp_path, monkeypatch, mode, category, logging_fails,
):
    from app.utils import consent_gate as consent
    monkeypatch.setattr(
        "app.utils.lifecycle_hooks.before_tool",
        AsyncMock(return_value="hook refused probe" if mode == "hook" else None),
    )
    monkeypatch.setattr(
        "app.services.agent_enforcement.call_refusal",
        lambda *a: "agent refused probe" if mode == "agent" else None,
    )

    async def gate(**kwargs):
        if mode == "gate_error":
            raise RuntimeError("approval unavailable")
        yield {
            "type": consent.DECISION_EVENT, "approved": False,
            "answer": {"answered_by": "the user", "answer": "declined probe"},
        }

    monkeypatch.setattr(consent, "consent_gate", gate)
    monkeypatch.setattr(consent, "fails_closed", lambda *a: mode == "gate_error")
    monkeypatch.setattr(consent, "op_for_call", lambda *a: "*")
    if logging_fails:
        def broken_log(**kwargs):
            raise OSError("audit unavailable")
        monkeypatch.setattr(audit, "log_tool_execution", broken_log)
    manager = AsyncMock()
    ctx = _make_ctx(project_root=str(tmp_path), mcp_manager=manager)
    events = await _collect_events(ctx)
    manager.call_tool.assert_not_awaited()
    result = next(e for e in events if e["type"] == "_tool_result")
    expected = {
        "hook": "hook refused probe", "agent": "agent refused probe",
        "consent": "declined probe", "gate_error": "approval unavailable",
    }[mode]
    assert expected in result["result"]
    if logging_fails:
        assert rows(log_dir) == []
    else:
        (row,) = rows(log_dir)
        assert row["status"] == "refused" and row["error"] == category
        assert row["conversation_id"] == ctx.conversation_id
        assert row["tool_use_id"] == ctx.tool_id
        assert row["verified"] is None and row["ms"] >= 0


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["raise", "timeout"])
async def test_execution_failure_leaves_one_correlated_row(log_dir, tmp_path, monkeypatch, mode):
    monkeypatch.setenv("TOOL_EXEC_TIMEOUT", "1")

    async def fail(*args, **kwargs):
        if mode == "timeout":
            await asyncio.sleep(30)
        raise RuntimeError("audit exception probe")

    manager = AsyncMock()
    manager.call_tool.side_effect = fail
    ctx = _make_ctx(
        project_root=str(tmp_path), mcp_manager=manager,
        conversation_id="failure-conversation-full-id", tool_id="failure-call",
    )
    events = await _collect_events(ctx)
    manager.call_tool.assert_awaited_once()
    result = next(e for e in events if e["type"] == "tool_result_for_model")
    expected = "timed out" if mode == "timeout" else "audit exception probe"
    assert expected in result["content"]
    (row,) = rows(log_dir)
    assert row["status"] == ("timeout" if mode == "timeout" else "error")
    assert expected in row["error"]
    assert row["conversation_id"] == ctx.conversation_id
    assert row["tool_use_id"] == ctx.tool_id
    assert row["verified"] is None
    assert row["ms"] >= (900 if mode == "timeout" else 0)


@pytest.mark.asyncio
async def test_post_audit_failure_does_not_duplicate_execution_row(log_dir, tmp_path, monkeypatch):
    monkeypatch.setattr("app.mcp.signing.verify_tool_result", lambda *a: (True, None))
    monkeypatch.setattr("app.mcp.signing.strip_signature_metadata", lambda result: result)
    manager = AsyncMock()
    manager.call_tool.return_value = {"content": [{"type": "text", "text": "completed"}]}
    ctx = _make_ctx(project_root=str(tmp_path), mcp_manager=manager)
    ctx.executor._format_tool_result.side_effect = RuntimeError("display failed")
    events = await _collect_events(ctx)
    manager.call_tool.assert_awaited_once()
    assert any("display failed" in str(e.get("content", "")) for e in events)
    (row,) = rows(log_dir)
    assert row["status"] == "ok"
    assert row["tool_use_id"] == ctx.tool_id


@pytest.mark.asyncio
async def test_cancellation_is_not_misreported_as_execution_error(log_dir, tmp_path):
    manager = AsyncMock()
    manager.call_tool.side_effect = asyncio.CancelledError()
    ctx = _make_ctx(project_root=str(tmp_path), mcp_manager=manager)
    with pytest.raises(asyncio.CancelledError):
        await _collect_events(ctx)
    manager.call_tool.assert_awaited_once()
    (row,) = rows(log_dir)
    assert row["status"] == "cancelled"
    assert row["error"] == "executor task cancelled; execution outcome unknown"
    assert row["tool_use_id"] == ctx.tool_id


@pytest.mark.asyncio
@pytest.mark.parametrize("logging_fails", [False, True])
async def test_task_cancellation_propagates_without_tool_error(
    log_dir, tmp_path, monkeypatch, logging_fails,
):
    from unittest.mock import Mock
    from app.tool_execution import execute_single_tool

    started = asyncio.Event()
    finished = asyncio.Event()

    async def waiting(*args, **kwargs):
        started.set()
        try:
            await asyncio.Future()
        finally:
            finished.set()

    manager = AsyncMock()
    manager.call_tool.side_effect = waiting
    ctx = _make_ctx(project_root=str(tmp_path), mcp_manager=manager)
    events = []
    if logging_fails:
        monkeypatch.setattr(audit, "log_tool_execution",
                            Mock(side_effect=OSError("audit unavailable")))

    async def consume():
        async for event in execute_single_tool(ctx):
            events.append(event)

    task = asyncio.create_task(consume())
    try:
        await asyncio.wait_for(started.wait(), 5)
        task.cancel("PRIVATE_CANCEL_REASON")
        with pytest.raises(asyncio.CancelledError):
            await task
        await asyncio.wait_for(finished.wait(), 1)
    finally:
        if not task.done():
            task.cancel()
        await asyncio.gather(task, return_exceptions=True)
    manager.call_tool.assert_awaited_once()
    assert not any(e["type"] in ("_tool_result", "tool_result_for_model") for e in events)
    if logging_fails:
        assert rows(log_dir) == []
    else:
        (row,) = rows(log_dir)
        assert row["status"] == "cancelled"
        assert row["conversation_id"] == ctx.conversation_id
        assert row["tool_use_id"] == ctx.tool_id
        assert row["verified"] is None and row["ms"] >= 0
        assert "PRIVATE_CANCEL_REASON" not in json.dumps(row)


@pytest.mark.asyncio
async def test_cancellation_after_audit_keeps_recorded_outcome(log_dir, tmp_path, monkeypatch):
    monkeypatch.setattr("app.mcp.signing.verify_tool_result", lambda *a: (True, None))
    monkeypatch.setattr("app.mcp.signing.strip_signature_metadata", lambda result: result)
    manager = AsyncMock()
    manager.call_tool.return_value = {"content": [{"type": "text", "text": "completed"}]}
    ctx = _make_ctx(project_root=str(tmp_path), mcp_manager=manager)
    ctx.executor._format_tool_result.side_effect = asyncio.CancelledError()
    with pytest.raises(asyncio.CancelledError):
        await _collect_events(ctx)
    manager.call_tool.assert_awaited_once()
    (row,) = rows(log_dir)
    assert row["status"] == "ok" and row["tool_use_id"] == ctx.tool_id


@pytest.mark.asyncio
@pytest.mark.parametrize("grant,own,expected", [
    (None, None, 300),
    (1200, None, 1230),
    (None, 600, 630),
    (1200, 600, 1230),
    (60, 60, 300),
])
async def test_timeout_reports_the_deadline_used_by_the_executor(
    log_dir, tmp_path, monkeypatch, grant, own, expected,
):
    from pydantic import BaseModel
    from app.mcp.enhanced_tools import DirectMCPTool
    from app.mcp.tools.base import BaseMCPTool

    class Input(BaseModel):
        pass

    class Probe(BaseMCPTool):
        name: str = "deadline_probe"
        description: str = "Declare a tool-specific wait deadline"
        InputSchema = Input

        def exec_timeout_for(self, args):
            return own

        async def execute(self, **kwargs):
            pytest.fail("The simulated timeout must not execute the tool")

    monkeypatch.setenv("TOOL_EXEC_TIMEOUT", "300")
    monkeypatch.setattr("app.context.get_task_shell_timeout", lambda: grant)
    deadlines = []

    async def expire(coro, timeout, ctx):
        deadlines.append(timeout)
        coro.close()
        raise asyncio.TimeoutError()

    monkeypatch.setattr("app.tool_execution._await_tool_result", expire)
    ctx = _make_ctx(
        project_root=str(tmp_path), args={}, actual_tool_name="deadline_probe",
        tool_name="deadline_probe",
        all_tools=[DirectMCPTool(Probe())] if own is not None else [],
        mcp_manager=None if own is not None else AsyncMock(),
    )
    events = await _collect_events(ctx)
    assert deadlines == [expected]
    result = next(e for e in events if e["type"] == "tool_result_for_model")
    display = next(e for e in events if e["type"] == "tool_display")
    message = f"timed out after {expected}s"
    assert message in result["content"] and message in display["result"]
    (row,) = rows(log_dir)
    assert row["status"] == "timeout" and message in row["error"]
    assert row["tool_use_id"] == ctx.tool_id
