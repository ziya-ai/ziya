"""Oversized text capture through the real executor and the saved surfaces.

The store is mocked only at the retain boundary; execution, the save renderer,
CLI stream/history/session, and structured output are production code.
"""
import asyncio
import io
import json
import sys
from types import SimpleNamespace, ModuleType
from unittest.mock import MagicMock

import pytest
from pydantic import BaseModel

from app.mcp.tools.base import BaseMCPTool
from app.mcp.enhanced_tools import DirectMCPTool
from app.tool_execution import ToolExecContext, execute_single_tool

HANDLE = 'tr-' + 'a' * 32
RECEIPT = {'handle': HANDLE, 'total_chars': 120025, 'sha256': 'b' * 64}
NOTICE = '[Retained normalized tool text: ' + HANDLE + '; read with tool_result_read.]\n'


@pytest.fixture(autouse=True)
def isolated(tmp_path, monkeypatch):
    monkeypatch.setenv('HOME', str(tmp_path))
    monkeypatch.setenv('ZIYA_HOME', str(tmp_path / 'home'))
    monkeypatch.setenv('ZIYA_DISABLE_PLUGINS', '1')
    monkeypatch.setenv('ZIYA_ENABLE_CHAT_HISTORY', 'true')
    from app.context import set_project_root, set_conversation_id
    set_project_root(str(tmp_path))
    set_conversation_id('test-retained')
    from app.mcp import builtin_tools
    builtin_tools.invalidate_category_cache()
    from app.mcp.permissions import get_permissions_manager
    monkeypatch.setattr(get_permissions_manager(), 'get_permissions', lambda: {})


class Input(BaseModel):
    pass


class Probe(BaseMCPTool):
    name: str = 'retention_probe'
    description: str = 'Return a large text page'
    InputSchema = Input

    async def execute(self, **kwargs):
        return {'content': [{'type': 'text', 'text': ('record value\n' * 10000) + 'TAIL_CURSOR'}]}


class Reader(BaseMCPTool):
    name: str = 'tool_result_read'
    description: str = 'Reader availability sentinel'
    InputSchema = Input

    async def execute(self, **kwargs):
        return {'content': [{'type': 'text', 'text': 'reader'}]}


@pytest.mark.asyncio
@pytest.mark.parametrize('size', [1000, 10000])
async def test_executor_private_result_and_display_carry_receipt(tmp_path, monkeypatch, size):
    source = 'record value\n' * size + 'TAIL_CURSOR'
    async def produce(self, **kwargs):
        return {'content':[{'type':'text','text':source}]}
    monkeypatch.setattr(Probe, 'execute', produce)
    calls = []
    mod = ModuleType('app.utils.tool_result_store')
    def retain(text, **scope):
        calls.append((text, scope))
        return dict(RECEIPT, total_chars=len(text))
    mod.retain = retain
    async def run_on_store_pool(fn, /, *args, **kwargs):
        return fn(*args, **kwargs)
    mod.run_on_store_pool = run_on_store_pool
    monkeypatch.setitem(sys.modules, mod.__name__, mod)
    manager = MagicMock()
    manager._exceeds_turn_ceiling.return_value = False
    manager._is_repetitive_call.return_value = False
    ctx = ToolExecContext(
        tool_id='actual-invocation', tool_name='retention_probe', actual_tool_name='retention_probe',
        args={}, all_tools=[DirectMCPTool(Probe()), DirectMCPTool(Reader())],
        internal_tool_names=set(), mcp_manager=manager, project_root=str(tmp_path),
        conversation_id='test-retained', conversation=[], recent_commands=[],
        inter_tool_delay={'current': 0, 'min': 0, 'decay_factor': 1},
        iteration_start_time=0, track_yield_fn=lambda x:x, drain_feedback_fn=lambda:[],
        executor=SimpleNamespace(_get_tool_header=lambda *a:'probe',
                                 _infer_syntax_hint=lambda *a:'text',
                                 _format_tool_result=lambda name,text,args:text))
    events = [e async for e in execute_single_tool(ctx)]
    private = next(e for e in events if e['type'] == '_tool_result')
    assert 'record value' in private['result']  # The real path ran.
    assert calls, 'oversized normalized source was not retained'
    assert calls[0][0].endswith('TAIL_CURSOR')
    assert calls[0][1]['tool_use_id'] == 'actual-invocation'
    assert HANDLE in private['result']
    display = next(e for e in events if e['type'] == 'tool_display')
    assert display['retained_result']['handle'] == HANDLE
    assert len(display['result']) <= 10000
    if size == 1000:
        assert private['result'].endswith(source)
        assert 'TAIL_CURSOR' not in display['result']
        from app.utils.server_turn import render_tool_block
        saved = render_tool_block({}, display, '')
        assert HANDLE in saved and 'TAIL_CURSOR' not in saved
    else:
        assert len(private['result']) == 100000


def test_server_save_keeps_receipt_ahead_of_long_shell_echo():
    from app.utils.server_turn import render_tool_block
    rendered = render_tool_block(
        {'args': {'command': 'echo ' + 'x' * 15000}},
        {'tool_name':'run_shell_command', 'result':NOTICE + 'preview',
         'retained_result':dict(RECEIPT, notice=NOTICE)}, '')
    assert 'tool:mcp_run_shell_command' in rendered
    assert HANDLE in rendered, 'saved shell echo displaced receipt'


@pytest.mark.asyncio
@pytest.mark.parametrize('structured', [False, True])
async def test_cli_ask_save_load_preserves_receipt_not_payload(tmp_path, monkeypatch, structured):
    from app.cli import CLI, save_session, load_session
    from app.utils.cli_structured_output import StructuredSink
    cli = CLI.__new__(CLI)
    cli._background_init_task = None
    monkeypatch.setattr(CLI, 'model', property(lambda self: object()))
    cli.history, cli.files = [], []
    cli._attached_chat_id = None
    cli._session_id = 'retained-test'
    cli._session_name = None
    cli._session_start_time = None
    if structured:
        cli._structured_sink = StructuredSink('json', out=io.StringIO())
    async def stream():
        yield {'type':'tool_display', 'tool_id':'t', 'tool_name':'retention_probe',
               'result':NOTICE + 'PRIVATE_BIG_PAYLOAD',
               'retained_result':dict(RECEIPT, notice=NOTICE)}
        yield {'type':'text', 'content':'Answer.'}
    async def run(question, stream_enabled):
        return await cli._stream_handler(stream(), False)
    cli._run_with_tools_and_validate = run
    monkeypatch.setattr('app.cli.get_session_dir', lambda:tmp_path)
    answer = await cli.ask('Question?', stream=False)
    assert answer == 'Answer.'
    sid = save_session(cli, cleanup=False)
    loaded = load_session(sid)
    text = loaded['history'][-1]['content']
    assert 'Answer.' in text
    assert HANDLE in text, 'CLI persisted only prose; result handle lost'
    assert 'PRIVATE_BIG_PAYLOAD' not in text
    assert loaded['id'] == 'retained-test'
    if structured:
        doc = cli._structured_sink.result_document(answer, conversation_id=cli.conversation_id)
        assert doc['tool_calls'][0]['retained_result']['handle'] == HANDLE


def test_reader_page_sanitizer_is_verbatim():
    from app.utils.tool_result_sanitizer import sanitize_for_context
    page = json.dumps({'text': 'A' * 500, 'offset': 0, 'next_offset': 500, 'eof': False})
    assert sanitize_for_context(page, tool_name='tool_result_read') == page
