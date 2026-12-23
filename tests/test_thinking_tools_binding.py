"""Signed thinking is bound to the tools array, and a load changes it mid-turn.

2026-12-22, opus-5-6 on Bedrock: a turn that called load_server_tools died at
iteration 3 with "messages.21.content.0: Invalid signature in thinking
block. The block is bound to a different conversation ... The tools list
differs from the one this block was created with."  The MCP_LOADED rebuild
appends the loaded server's tools, and the next request still echoed the
thinking signed under the old array.  The one-per-turn signature retry did
not save it (spent, or never reached), so the turn ended.

Drives the real ``stream_with_tools`` loop with the load harness of
tests/test_mcp_ondemand.py.
"""
import copy
import json
import os
import sys
from unittest.mock import MagicMock, patch

import pytest

sys.path.insert(0, os.path.dirname(__file__))
import test_mcp_ondemand as mo  # noqa: E402

from app.providers.base import (StreamEnd, ThinkingBlock, ToolUseEnd,  # noqa: E402
                                ToolUseInput, ToolUseStart)
from app.utils import mcp_ondemand as od  # noqa: E402
from app.utils.thinking_signature import tools_fingerprint  # noqa: E402


@pytest.fixture(autouse=True)
def _fresh_usage_throttle():
    """The loop stamps mcp:jira, and capability_usage drops a repeat stamp of
    a key for 60 s (module-level ``_recent``): left set, a later test that
    loads jira and reads last_used_map() finds nothing
    (test_mcp_ondemand::test_loader_whole_and_partial_are_cumulative)."""
    from app.utils import capability_usage
    capability_usage._recent.clear()
    yield
    capability_usage._recent.clear()


# -- the fingerprint ----------------------------------------------------------

def test_fingerprint_is_order_sensitive_and_key_order_insensitive():
    a, b = {"name": "a", "x": 1}, {"name": "b"}
    assert tools_fingerprint([a, b]) == tools_fingerprint([{"x": 1, "name": "a"}, {"name": "b"}])
    assert tools_fingerprint([a, b]) != tools_fingerprint([b, a])
    assert tools_fingerprint([a]) != tools_fingerprint([a, b])
    assert tools_fingerprint(None) == tools_fingerprint([])


# -- the loop -----------------------------------------------------------------

class _Provider(mo._Provider):
    """Records each request's conversation and echoes thinking like Bedrock."""

    def __init__(self, script):
        super().__init__(script)
        self.convs = []

    async def stream_response(self, conversation, system_content, tools, config):
        self.convs.append(copy.deepcopy(conversation))
        async for ev in super().stream_response(conversation, system_content, tools, config):
            yield ev

    def build_assistant_message(self, text, tool_uses, thinking_blocks=None, **_kw):
        msg = super().build_assistant_message(text, tool_uses)
        blocks = [{k: v for k, v in b.items() if k != "_index"} for b in thinking_blocks or []]
        msg["content"] = blocks + msg["content"]
        return msg

    def supports_feature(self, name):
        return name == "thinking_passback"


def _thinking(conv):
    return [b for m in conv if isinstance(m.get("content"), list)
            for b in m["content"] if isinstance(b, dict) and b.get("type") == "thinking"]


def _script(tid, tag):
    args = {"name": "jira", "tag": tag}
    return [[ThinkingBlock(content="find the tool", signature="SIG", index=0),
             ToolUseStart(id=tid, name=od.LOADER_TOOL, index=1),
             ToolUseInput(partial_json=json.dumps(args), index=1),
             ToolUseEnd(id=tid, name=od.LOADER_TOOL, input=args, index=1),
             StreamEnd(stop_reason="tool_use")],
            mo.FINAL]


async def _run(loads):
    cid = f"thinking-tools-{'load' if loads else 'refuse'}"
    provider = _Provider(_script(f"t-{cid}", cid))
    ex, fake_exec = mo._executor(provider, loads, cid)
    mgr = MagicMock(); mgr.is_initialized = True
    with patch("app.mcp.manager.get_mcp_manager", return_value=mgr), \
         patch("app.tool_execution.execute_single_tool", fake_exec), \
         patch("app.tool_batch.execute_single_tool", fake_exec, create=True), \
         patch("app.streaming_tool_executor.StreamingToolExecutor._FEEDBACK_GRACE_SECONDS", 0, create=True):
        async for _ev in ex.stream_with_tools(messages=[{"role": "user", "content": "Go"}], tools=[],
                                              conversation_id=cid):
            pass
    return provider


@pytest.mark.asyncio
async def test_a_load_drops_thinking_signed_under_the_old_tools():
    provider = await _run(loads=True)
    assert len(provider.convs) == 2, "harness: expected one tool round then final text"
    assert mo.JIRA_SCHEMA in provider.tools_sent[1], "the tools array did not change"
    assert _thinking(provider.convs[1]) == [], (
        "the request after a load still echoes thinking signed under the old "
        "tools array; the API rejects it as bound to a different conversation")
    # The rest of the assistant turn is intact.
    assert any(b.get("type") == "tool_use" for m in provider.convs[1]
               if isinstance(m.get("content"), list) for b in m["content"])


@pytest.mark.asyncio
async def test_without_a_tools_change_thinking_is_still_echoed():
    provider = await _run(loads=False)
    assert len(provider.convs) == 2
    assert provider.tools_sent[0] == provider.tools_sent[1]
    assert [b["signature"] for b in _thinking(provider.convs[1])] == ["SIG"]


# -- the continuation ---------------------------------------------------------
# Measured on opus-5-6, 2026-12-22, with a real signed block: the old
# continuation shape (no tools, no thinking config) is rejected on signature;
# the turn's tools with tool_choice none and its thinking config is accepted
# and the model continues from its reasoning.  Carrying the reasoning as text
# instead (assistant text, or beside the tool result) drew stop_reason
# refusal with empty content, so the continuation keeps the signed blocks.

def _continuation_src():
    src = open("app/streaming_tool_executor.py").read()
    start = src.index("async def _continue_incomplete_code_block")
    import re
    nxt = re.compile(r"\n    (?:async )?def ").search(src, start + 10)
    return src[start:nxt.start() if nxt else len(src)], src


def test_continuation_keeps_the_turns_tools_and_thinking_for_echoed_blocks():
    fn, src = _continuation_src()
    cfg = fn[fn.index("continuation_config = ProviderConfig("):]
    cfg = cfg[:cfg.index("\n            )\n")]
    assert "suppress_tools=not _keep_thinking" in cfg
    assert 'tool_choice="none" if _keep_thinking' in cfg
    assert "thinking=getattr(self, '_turn_request_thinking', None) if _keep_thinking" in cfg
    assert "(self._turn_request_tools if _keep_thinking else [])" in fn, (
        "the continuation is sent without the tools its echoed thinking is bound to")
    assert "_strip_thinking_blocks(continuation_conversation)" not in fn, (
        "the continuation must keep the turn's reasoning, not drop it")
    # What it re-sends is recorded next to the main request.
    main = src.index("_provider_stream = StoppableStream(self.provider.stream_response(")
    assert "self._turn_request_tools = bedrock_tools" in src[main - 1500:main]


def test_tool_choice_reaches_both_anthropic_payloads():
    from app.providers.base import ProviderConfig
    assert ProviderConfig().tool_choice is None
    assert 'body["tool_choice"] = {"type": config.tool_choice or "auto"}' in \
        open("app/providers/bedrock.py").read()
    assert 'kwargs["tool_choice"] = {"type": config.tool_choice}' in \
        open("app/providers/anthropic_direct.py").read()
