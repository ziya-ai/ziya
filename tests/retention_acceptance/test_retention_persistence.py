"""Receipt survival tests at actual persistence/replay boundaries.

Fixed receipts in component tests are explicitly not evidence of successful
capture or authorization; test_provider_retention covers actual capture.
"""
import io
import json
import re
from types import MethodType

import pytest

from .test_provider_retention import HANDLE, handle_in, reconstruct, run_text, thread_text

RECEIPT = '[Retained tool result: tr-' + 'a' * 32 + '; total_chars=25000; read with result_read.]'
RECEIPT_META = {'handle': 'tr-' + 'a' * 32, 'total_chars': 25000,
                'sha256': 'b' * 64, 'notice': RECEIPT + '\n'}


def sse(obj):
    return 'data: ' + json.dumps(obj) + '\n\n'


@pytest.mark.asyncio
async def test_actual_medium_result_saved_reloaded_folded_then_recovered(isolated):
    root, _ = isolated
    from app.models.chat import ChatCreate
    from app.storage.chats import ChatStorage
    from app.utils.server_turn import TurnAssembler
    from app.utils.tool_history_rewrite import FoldSettings, rewrite_tool_history
    from app.utils.tributary_recall import recall
    source = thread_text(500)
    store = ChatStorage(root.parent / 'home' / 'projects' / 'acceptance-project')
    chat = store.create(ChatCreate(title='Retained result acceptance'))
    from app.context import set_conversation_id
    set_conversation_id(chat.id)
    actual, events = await run_text(root, source)
    assembler = TurnAssembler()
    for event in events:
        if event.get('type') == 'tool_start':
            assembler.feed(sse({'tool_start': event}))
        elif event.get('type') == 'tool_display':
            assembler.feed(sse({'tool_result': event}))
        elif event.get('type') == 'text':
            assembler.feed(sse({'content': event['content']}))
    record = store._read_json(store._chat_file(chat.id))
    record['messages'] = [
        {'id': 'h0', 'role': 'human', 'content': 'read it', 'timestamp': 1},
        {'id': 'a0', 'role': 'assistant', 'content': assembler.content, 'timestamp': 2},
    ]
    store._write_json(store._chat_file(chat.id), record)
    reloaded = store._read_json(store._chat_file(chat.id))
    assert 'DONE without repeating' in reloaded['messages'][1]['content']
    assert 'HEAD first clause.' in reloaded['messages'][1]['content']
    handle = handle_in(reloaded['messages'][1]['content'])
    assert handle == handle_in(actual)
    history = [{'type': 'human', 'content': 'read'},
               {'type': 'ai', 'content': reloaded['messages'][1]['content']},
               {'type': 'human', 'content': 'later'}, {'type': 'ai', 'content': 'later answer'},
               {'type': 'human', 'content': 'again'}, {'type': 'ai', 'content': 'again answer'}]
    folded = rewrite_tool_history(history, elide_redundant=False,
                                  fold=FoldSettings(enabled=True, min_calls=1, pressure_ratio=0.0))
    fold_handle = re.search(r'tb-[0-9a-f]{10}', folded[1]['content'])
    assert fold_handle, folded[1]
    recalled = recall(reloaded, fold_handle.group(0))
    assert recalled['found'] and handle in recalled['text']
    reconstruct(handle, source)


def test_server_saved_receipt_survives_long_shell_echo(isolated):
    from app.utils.server_turn import render_tool_block
    saved = render_tool_block(
        {'tool_name': 'run_shell_command', 'args': {'command': 'echo ' + 'long_arg ' * 1800}},
        {'tool_name': 'run_shell_command', 'result': RECEIPT + '\npreview', 'verified': True, 'retained_result': RECEIPT_META}, '')
    assert 'tool:mcp_run_shell_command' in saved
    assert HANDLE.search(saved), 'Shell echo displaced the leading receipt before the persistence cap'


@pytest.mark.asyncio
@pytest.mark.parametrize('fmt', [None, 'json', 'stream-json'], ids=['normal', 'json', 'stream-json'])
async def test_cli_ask_save_resume_history_keeps_receipt(isolated, monkeypatch, fmt):
    from app.cli import CLI, save_session, load_session
    from app.utils.cli_structured_output import StructuredSink
    root, _ = isolated
    cli = CLI.__new__(CLI)
    cli._background_init_task = None
    cli._model = object()
    cli._init_error = None
    cli._attached_chat_id = None
    cli._session_id = 'acceptance-session'
    cli._session_name = None
    cli._session_start_time = None
    cli._structured_sink = StructuredSink(fmt, io.StringIO()) if fmt else None
    cli.history, cli.files = [], []
    chunks = [
        {'type': 'tool_start', 'tool_id': 't', 'tool_name': 'retention_probe', 'args': {}},
        {'type': 'tool_display', 'tool_id': 't', 'tool_name': 'retention_probe', 'result': RECEIPT + '\npreview', 'retained_result': RECEIPT_META},
        {'type': 'text', 'content': 'Answer deliberately omits any handle.'},
    ]

    async def stream():
        for chunk in chunks:
            yield chunk

    async def model(self, question, stream=True):
        return await self._stream_handler(globals_stream(), stream=False)

    globals_stream = stream
    monkeypatch.setattr(cli, '_run_with_tools_and_validate', MethodType(model, cli))
    answer = await cli.ask('read the page', stream=False)
    assert 'Answer deliberately' in answer
    sid = save_session(cli, cleanup=False)
    resumed = load_session(sid)
    assert resumed['history'][0]['content'] == 'read the page'
    # This assertion catches normal AND structured sink loss; showing the
    # handle in tool_calls JSON alone is not CLI next-turn/session history.
    assert HANDLE.search(json.dumps(resumed['history'])), 'CLI session history discarded retained-result receipt'
    cli.history = resumed['history']
    messages = cli._build_messages('Now read the tail')
    assert HANDLE.search(str(messages)), 'Receipt survived file but disappeared from next model messages'
