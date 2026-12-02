"""Retry budgets through the executor, with real builtin tool dispatch."""
import asyncio
from unittest.mock import MagicMock, patch

import pytest
from pydantic import BaseModel

from app.mcp.tools.base import BaseMCPTool
from app.providers.base import StreamEnd, TextDelta, ToolUseEnd, ToolUseStart
from .test_e2e_pipeline import MockLLMProvider


class FlakyProvider(MockLLMProvider):
    def __init__(self, script):
        super().__init__([])
        self.script = iter(script)
        self.attempts = 0
        self.completed = 0

    async def stream_response(self, messages, system_content, tools, config):
        self.attempts += 1
        step = next(self.script)  # Unexpected extra calls must fail.
        if step == "fault":
            raise RuntimeError("ServiceUnavailableException: temporarily unavailable")
        if step == "tool":
            tid = f"probe-{self.attempts}"
            yield ToolUseStart(id=tid, name="retry_probe", index=0)
            yield ToolUseEnd(id=tid, name="retry_probe", input={}, index=0)
        else:
            yield TextDelta(content="ALL-DONE")
        self.completed += 1
        yield StreamEnd(stop_reason="tool_use" if step == "tool" else "end_turn")


@pytest.mark.asyncio
@pytest.mark.timeout(120)
@pytest.mark.parametrize("persistent", [False, True])
async def test_retry_budget_is_per_fault_episode(tmp_path, monkeypatch, persistent):
    for key, value in {
        "HOME": str(tmp_path), "ZIYA_HOME": str(tmp_path / "home"),
        "ZIYA_USER_CODEBASE_DIR": str(tmp_path), "ZIYA_ENDPOINT": "bedrock",
        "ZIYA_MODEL": "sonnet4.0", "ZIYA_ENABLE_MCP": "true",
        "ZIYA_DISABLE_PLUGINS": "1", "ZIYA_MODE": "test",
    }.items():
        monkeypatch.setenv(key, value)
    calls = []

    class Input(BaseModel):
        pass

    class Probe(BaseMCPTool):
        name: str = "retry_probe"
        description: str = "Successful retry-episode probe"
        InputSchema = Input

        async def execute(self, **kwargs):
            calls.append(True)
            return {"content": [{"type": "text", "text": "probe completed"}]}

    script = (["tool"] + ["fault"] * 40 if persistent else
              ["fault", "tool"] * 7 + ["fault", "text"])
    provider = FlakyProvider(script)
    manager = MagicMock()
    manager.is_initialized = True
    manager._exceeds_turn_ceiling.return_value = False
    manager._is_repetitive_call.return_value = False
    real_sleep = asyncio.sleep

    async def fast_sleep(delay, *args, **kwargs):
        await real_sleep(0, *args, **kwargs)

    from app.streaming_tool_executor import StreamingToolExecutor
    with patch.object(StreamingToolExecutor, "__init__", lambda self, **kw:
                      self.__dict__.update(
                          provider=provider, bedrock=None, model_id="mock-model",
                          model_config={"family": "claude", "token_limit": 200000,
                                        "max_output_tokens": 4096, "name": "mock",
                                        "supports_extended_context": False},
                          temperature_override=None, max_tokens_override=None)), \
         patch("app.mcp.manager.get_mcp_manager", return_value=manager), \
         patch("app.mcp.enhanced_tools.create_secure_mcp_tools", return_value=[]), \
         patch("asyncio.sleep", side_effect=fast_sleep):
        events = [e async for e in StreamingToolExecutor().stream_with_tools(
            [{"role": "user", "content": "Run the probe"}],
            extra_tools=[Probe()], conversation_id="retry-episodes")]
    errors = [e for e in events if e.get("error") or e.get("type") == "error"]
    text = "".join(e.get("content", "") for e in events if e.get("type") == "text")
    assert len(calls) == (1 if persistent else 7)
    assert provider.completed == (1 if persistent else 8)
    assert provider.attempts == (7 if persistent else 16)
    assert bool(errors) is persistent
    assert ("ALL-DONE" in text) is not persistent
