"""
Building a StreamingToolExecutor must not run on the event loop.

Stall-watchdog capture (2026-11-20, second dump): the loop made no callback
for over 4 s inside ``execute_task_block -> StreamingToolExecutor.__init__
-> get_persistent_bedrock_client -> CustomBedrockClient.__init__ ->
gc.collect()``.  The first executor for a model misses the client cache and
builds a boto3 session, calls STS (with sleeping retries) and, until this
fix, forced a full garbage collection — all synchronously in a coroutine.

Two things are asserted: the constructor runs off the loop thread at both
coroutine call sites, and ``CustomBedrockClient`` no longer forces a
collection.
"""

import asyncio
import gc
import threading
from unittest.mock import MagicMock, patch

import pytest

from app.agents import task_executor
from app.models.task_card import Block


def _recording_executor(record):
    class _Exec:
        def __init__(self, *args, **kwargs):
            record.append((threading.get_ident(), kwargs))

        async def stream_with_tools(self, messages, tools=None,
                                    project_root=None, **_):
            yield {"type": "text", "content": "done"}
    return _Exec


def test_task_block_builds_its_executor_off_the_loop(tmp_path):
    built, seen = [], {}
    block = Block(block_type="task", id="b-exec", name="T",
                  instructions="do it")

    async def main():
        seen["loop_thread"] = threading.get_ident()
        try:
            await task_executor.execute_task_block(
                block, project_root=str(tmp_path), project_id="proj-1")
        except task_executor.TaskExecutorError:
            pass

    with patch("app.streaming_tool_executor.StreamingToolExecutor",
               _recording_executor(built)), \
         patch("app.agents.models.ModelManager.get_state",
               return_value={"aws_region": "us-east-1",
                             "aws_profile": "prof-x", "current_model": "f"}), \
         patch("app.mcp.enhanced_tools.create_secure_mcp_tools",
               return_value=[]):
        asyncio.run(main())

    assert len(built) == 1, built
    ident, kwargs = built[0]
    # The arguments still arrive (seam: to_thread forwards kwargs).
    assert kwargs["profile_name"] == "prof-x"
    assert kwargs["region"] == "us-east-1"
    assert ident != seen["loop_thread"], (
        "StreamingToolExecutor was constructed on the event loop thread")


class _Stop(Exception):
    pass


def test_delegate_builds_its_executor_off_the_loop(tmp_path):
    from app.agents import delegate_manager as dm
    from app.models.delegate import DelegateSpec
    built, seen = [], {}

    def fake_build(**kwargs):
        raise _Stop()

    mgr = object.__new__(dm.DelegateManager)
    mgr.project_dir = tmp_path / "meta"
    spec = DelegateSpec(delegate_id="d1", name="D",
                        project_root=str(tmp_path), model_tier="small")

    async def main():
        seen["loop_thread"] = threading.get_ident()
        with pytest.raises(_Stop):
            async for _ in mgr._create_delegate_stream(
                    spec, [{"content": "q"}], "plan-1"):
                pass

    with patch.object(dm, "ziya_env", return_value="bedrock"), \
         patch("app.streaming_tool_executor.StreamingToolExecutor",
               _recording_executor(built)), \
         patch("app.agents.models.ModelManager.get_state",
               return_value={"aws_profile": "prof-d", "aws_region": "us-west-2"}), \
         patch("app.server.build_messages_for_streaming", fake_build):
        asyncio.run(main())

    assert len(built) == 1, built
    ident, kwargs = built[0]
    assert kwargs["profile_name"] == "prof-d"
    assert kwargs["model_override"] == "small"
    assert ident != seen["loop_thread"], (
        "StreamingToolExecutor was constructed on the event loop thread")


def test_custom_bedrock_client_does_not_force_a_collection():
    from app.utils.custom_bedrock import CustomBedrockClient
    raw = MagicMock()
    raw.meta.region_name = "us-east-1"
    calls = []
    with patch.object(gc, "collect", lambda *a, **k: calls.append(a) or 0):
        client = CustomBedrockClient(raw, model_config={"k": "v"})
    # Positive: construction completed and kept what it was given.
    assert client.client is raw
    assert client.model_config == {"k": "v"}
    assert calls == [], "CustomBedrockClient.__init__ called gc.collect()"
