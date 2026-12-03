"""Actual legacy wrapper next-request seams; fake SDK transport only.

These do not claim the legacy path is used by the normal streaming CLI. They
pin the retention behavior of wrappers that ModelManager still constructs.
"""
import copy
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, MagicMock

import pytest
from langchain_core.messages import HumanMessage
from app.mcp.enhanced_tools import SecureMCPTool, DirectMCPTool
from app.mcp.builtin_tools import get_builtin_tools_for_category
from .test_provider_retention import handle_in, thread_text, reconstruct


def tools():
    return [SecureMCPTool(name='mcp_probe', description='page', mcp_tool_name='probe',
                          input_schema={'type':'object', 'properties':{}})] + [
        DirectMCPTool(cls()) for cls in get_builtin_tools_for_category('chat_history')
        if cls().name == 'tool_result_read']


async def events(items):
    for item in items:
        yield item


@pytest.mark.asyncio
@pytest.mark.parametrize('family', ['openai', 'anthropic'])
async def test_wrapper_retention_reaches_actual_next_sdk_request(isolated, family):
    root, _ = isolated
    source = thread_text(3000)
    manager = MagicMock()
    manager.call_tool = AsyncMock(return_value={'content':[{'type':'text','text':source}]})
    requests = []
    if family == 'openai':
        from app.agents.wrappers.openai_direct import DirectOpenAIModel
        model = DirectOpenAIModel.__new__(DirectOpenAIModel)
        model.model_name = 'mock'
        model.temperature = None
        model.max_output_tokens = 4096
        model.extra_body = {}
        model.max_tokens_param = 'max_tokens'
        model.mcp_manager = manager

        async def create(**kw):
            requests.append(copy.deepcopy(kw))
            call = NS(index=0, id='call-one', function=NS(name='mcp_probe', arguments='{}'))
            delta = NS(content=None, tool_calls=[call] if len(requests) == 1 else [])
            return events([NS(choices=[NS(delta=delta, finish_reason='tool_calls' if len(requests)==1 else 'stop')])])

        model.client = NS(chat=NS(completions=NS(create=create)))
    else:
        from app.agents.wrappers.anthropic_direct import DirectAnthropicModel
        from ..test_anthropic_direct_stop_reason import _FakeStream
        model = DirectAnthropicModel.__new__(DirectAnthropicModel)
        model.model_name, model.temperature, model.max_output_tokens = 'mock', None, 4096
        model.mcp_manager = manager

        def stream(**kw):
            requests.append(copy.deepcopy(kw))
            seq = ([NS(type='content_block_start', content_block=NS(type='tool_use', id='call-one', name='mcp_probe')),
                    NS(type='content_block_delta', delta=NS(type='input_json_delta', partial_json='{}'))]
                   if len(requests)==1 else [])
            return _FakeStream(seq)

        model.client = NS(messages=NS(stream=stream))
    output = [e async for e in model.astream([HumanMessage(content='read')], tools=tools())]
    manager.call_tool.assert_awaited_once()
    assert len(requests) == 2, output
    if family == 'openai':
        result = next(m['content'] for m in requests[1]['messages'] if m['role']=='tool')
    else:
        result = next(b['content'] for m in requests[1]['messages'] if isinstance(m['content'],list)
                      for b in m['content'] if b.get('type')=='tool_result')
    reconstruct(handle_in(result), source)


@pytest.mark.asyncio
async def test_secure_wrapper_does_not_use_supplied_owner_for_retention(isolated, monkeypatch):
    root, _ = isolated
    source = thread_text(3000)
    pool = NS(call_tool=AsyncMock(return_value={'content':[{'type':'text','text':source}]}))
    monkeypatch.setattr('app.mcp.connection_pool.get_connection_pool', lambda: pool)
    wrapper = tools()[0]
    result = await wrapper._arun({}, conversation_id='not-the-context-owner')
    pool.call_tool.assert_awaited_once()
    # Authoritative scope remains acceptance-owner. If this read fails after
    # capture succeeds, legacy wrapper argument was used as storage authority.
    reconstruct(handle_in(result), source)
