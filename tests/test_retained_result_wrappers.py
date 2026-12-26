"""Retention at the alternate consumers: DirectMCP, SecureMCP and the native SDK wrappers."""
import asyncio
import io
import json
import sys
from types import ModuleType, SimpleNamespace
from unittest.mock import MagicMock

import pytest
from pydantic import BaseModel

from app.mcp.tools.base import BaseMCPTool
from app.mcp.enhanced_tools import DirectMCPTool, SecureMCPTool

SOURCE = json.dumps({'messages': [{'text': 'record value. ' * 10000}], 'nextCursor': 'TAIL'})
HANDLE = 'tr-' + 'c' * 32


@pytest.fixture
def capture(tmp_path, monkeypatch):
    monkeypatch.setenv('HOME', str(tmp_path))
    monkeypatch.setenv('ZIYA_HOME', str(tmp_path / 'home'))
    monkeypatch.setenv('ZIYA_ENABLE_CHAT_HISTORY', 'true')
    from app.context import set_project_root, set_conversation_id
    set_project_root(str(tmp_path))
    set_conversation_id('wrapper-owner')
    from app.mcp import builtin_tools
    builtin_tools.invalidate_category_cache()
    monkeypatch.setattr(builtin_tools, 'get_enabled_builtin_tools',
                        lambda:[SimpleNamespace(name='tool_result_read')])
    from app.mcp.permissions import get_permissions_manager
    monkeypatch.setattr(get_permissions_manager(), 'get_permissions', lambda: {})
    calls = []
    mod = ModuleType('app.utils.tool_result_store')
    def retain(text, **scope):
        calls.append((text, scope))
        return {'handle': HANDLE, 'total_chars': len(text), 'sha256': 'd' * 64}
    mod.retain = retain
    async def run_on_store_pool(fn, /, *args, **kwargs):
        return fn(*args, **kwargs)
    mod.run_on_store_pool = run_on_store_pool
    monkeypatch.setitem(sys.modules, mod.__name__, mod)
    return calls


class Input(BaseModel):
    pass


class Probe(BaseMCPTool):
    name: str = 'wrapper_probe'
    description: str = 'Return monolithic text'
    InputSchema = Input
    async def execute(self, **kwargs):
        return {'content': [{'type': 'text', 'text': SOURCE}]}


@pytest.mark.asyncio
async def test_direct_async_retains_before_serialization(capture):
    result = await DirectMCPTool(Probe())._arun()
    assert 'record value' in str(result)
    assert capture, 'async wrapper bypassed retention'
    assert capture[0][0] == SOURCE
    assert HANDLE in result


def test_direct_sync_retains_before_serialization(capture):
    loop = asyncio.new_event_loop()
    asyncio.set_event_loop(loop)
    try:
        result = DirectMCPTool(Probe())._run()
    finally:
        loop.close()
        asyncio.set_event_loop(None)
    assert 'record value' in str(result)
    assert capture, 'sync wrapper bypassed retention'
    assert capture[0][0] == SOURCE
    assert HANDLE in result


def test_structured_reader_output_is_not_cut_again():
    from app.utils.cli_structured_output import StructuredSink
    sink = StructuredSink('json', out=io.StringIO())
    page = json.dumps({'text': 'word. ' * 600, 'next_offset': 3600, 'eof': False})
    sink.handle({'type': 'tool_display', 'tool_name': 'tool_result_read', 'tool_id': 'read', 'result': page})
    doc = sink.result_document('done', conversation_id='owner')
    assert doc['tool_calls'][0]['tool'] == 'tool_result_read'
    assert doc['tool_calls'][0]['result'] == page


@pytest.mark.asyncio
async def test_secure_wrapper_retains_before_own_cap(capture, monkeypatch):
    from unittest.mock import AsyncMock
    pool = SimpleNamespace(call_tool=AsyncMock(return_value={'content':[{'type':'text','text':SOURCE}]}))
    monkeypatch.setattr('app.mcp.connection_pool.get_connection_pool', lambda:pool)
    registry = MagicMock()
    registry.register_execution.return_value = 'secure-invocation'
    monkeypatch.setattr('app.mcp.enhanced_tools.get_execution_registry', lambda:registry)
    tool = SecureMCPTool(name='secure_probe', description='probe', mcp_tool_name='wrapper_probe')
    result = await tool._arun({}, conversation_id='not-authoritative')
    pool.call_tool.assert_awaited_once()
    assert 'record value' in result
    assert capture, 'secure wrapper used destructive formatter cap'
    assert capture[0][0] == SOURCE
    assert capture[0][1]['conversation_id'] == 'wrapper-owner'
    assert HANDLE in result


@pytest.mark.asyncio
@pytest.mark.parametrize('backend', ['openai', 'anthropic'])
async def test_native_wrapper_next_request_keeps_receipt(capture, backend):
    import copy
    from unittest.mock import AsyncMock
    from langchain_core.messages import HumanMessage
    requests = []
    manager = SimpleNamespace(call_tool=AsyncMock(return_value={'content':[
        {'type':'text','text':SOURCE}, {'type':'text','text':'SECOND_BLOCK'}]}))
    tools = [DirectMCPTool(Probe()), SimpleNamespace(name='tool_result_read', description='reader',
        args_schema=Input, metadata={})]
    if backend == 'openai':
        from app.agents.wrappers.openai_direct import DirectOpenAIModel
        model = DirectOpenAIModel.__new__(DirectOpenAIModel)
        model.extra_body = {}
        async def create(**kw):
            requests.append(copy.deepcopy(kw))
            async def chunks():
                if len(requests) == 1:
                    fn = SimpleNamespace(name='wrapper_probe', arguments='{}')
                    delta = SimpleNamespace(content=None, tool_calls=[SimpleNamespace(index=0,id='native-id',function=fn)])
                else:
                    delta = SimpleNamespace(content='DONE', tool_calls=None)
                yield SimpleNamespace(choices=[SimpleNamespace(delta=delta,finish_reason='stop')])
            return chunks()
        model.client = SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(create=create)))
    else:
        from app.agents.wrappers.anthropic_direct import DirectAnthropicModel
        model = DirectAnthropicModel.__new__(DirectAnthropicModel)
        class Stream:
            async def __aenter__(self):
                return self
            async def __aexit__(self, *args):
                return False
            def __aiter__(self):
                async def chunks():
                    if len(requests) == 1:
                        yield SimpleNamespace(type='content_block_start',content_block=SimpleNamespace(type='tool_use',id='native-id',name='wrapper_probe'))
                    else:
                        yield SimpleNamespace(type='content_block_delta',delta=SimpleNamespace(type='text_delta',text='DONE'))
                return chunks()
        def stream(**kw):
            requests.append(copy.deepcopy(kw))
            return Stream()
        model.client = SimpleNamespace(messages=SimpleNamespace(stream=stream))
    model.mcp_manager = manager
    model.model_name, model.temperature, model.max_output_tokens = 'mock', 0.3, 4096
    events = [e async for e in model.astream([HumanMessage(content='read')], tools=tools)]
    manager.call_tool.assert_awaited_once()
    assert any(e.get('content') == 'DONE' for e in events)
    assert len(requests) == 2
    assert capture, 'native wrapper skipped retained source'
    assert capture[0][0].endswith('SECOND_BLOCK')
    assert HANDLE in json.dumps(requests[1]['messages'])
    display = next(e for e in events if e['type'] == 'tool_display')
    assert display['retained_result']['handle'] == HANDLE


def test_reader_trust_is_not_elevated_to_local():
    from app.mcp.tool_result_demarcation import classify_trust
    assert classify_trust('mcp_tool_result_read') == 'low'
