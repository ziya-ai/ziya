"""retained_result_presentation contracts: live budget, saved projection, failure and gating."""
import sys
from types import ModuleType, SimpleNamespace

import pytest


@pytest.fixture
def prepared(tmp_path, monkeypatch):
    from app.utils import retained_result_presentation as rp
    monkeypatch.setattr(rp, 'reader_available', lambda tools:True)
    calls = []
    store = ModuleType('app.utils.tool_result_store')
    def retain(text, **scope):
        calls.append((text,scope))
        return {'handle':'tr-'+'a'*32,'total_chars':len(text),'sha256':'b'*64}
    store.retain = retain
    monkeypatch.setitem(sys.modules, store.__name__, store)
    return rp, calls, {'project_root':str(tmp_path),'conversation_id':'owner','tool_use_id':'id'}


def test_small_source_is_unchanged_without_store(prepared):
    rp, calls, scope = prepared
    text, receipt = rp.prepare_text('ordinary answer', tool_name='probe', **scope)
    assert text == 'ordinary answer' and receipt is None and calls == []


def test_medium_result_retained_before_saved_cap(prepared):
    rp, calls, scope = prepared
    original = 'word value. ' * 1000 + 'TAIL'
    text, receipt = rp.prepare_text(original, tool_name='probe', **scope)
    assert calls[0][0] == original
    assert receipt['handle'] in text and text.endswith(original)
    assert len(text) > 10000  # Live context is not reduced to the save cap.
    saved = rp.display_text(text, receipt)
    assert len(saved) <= 10000 and receipt['handle'] in saved
    assert original not in saved
    from app.utils.server_turn import render_tool_block
    block = render_tool_block({}, {'tool_name':'probe', 'result':saved, 'retained_result':receipt}, '')
    assert receipt['handle'] in block and 'TAIL' not in block


def test_large_shell_echo_alone_triggers_retention(prepared):
    rp, calls, scope = prepared
    text, receipt = rp.prepare_text('small output', tool_name='run_shell_command',
                                  args={'command':'echo '+ 'x'*11000}, **scope)
    assert calls[0][0] == 'small output' and receipt['handle'] in text


def test_json_pretty_expansion_triggers_retention(prepared):
    rp, calls, scope = prepared
    import json
    original = json.dumps([{'x':i} for i in range(650)], separators=(',',':'))
    assert len(original) < 10000
    text, receipt = rp.prepare_text(original, tool_name='probe', **scope)
    assert calls[0][0] == original and receipt['handle'] in text


def test_reader_not_normalized_or_retained(prepared):
    rp, calls, scope = prepared
    original = 'A' * 500
    text, receipt = rp.prepare_text(original, tool_name='tool_result_read', **scope)
    assert text == original and receipt is None and calls == []


def test_store_failure_has_no_false_receipt(prepared, monkeypatch):
    rp, calls, scope = prepared
    attempts = []
    def fail(*a, **k):
        attempts.append(a)
        raise OSError('PRIVATE_SOURCE_OR_PATH')
    monkeypatch.setattr(sys.modules['app.utils.tool_result_store'], 'retain', fail)
    monkeypatch.setattr('app.utils.tool_result_sanitizer.MAX_CONTEXT_RESULT_CHARS', 100000)
    # The live text is complete: nothing was lost, so nothing is announced.
    medium = 'word. ' * 2000
    text, receipt = rp.prepare_text(medium, tool_name='probe', **scope)
    assert receipt is None and text == medium
    # Cut at the live cap: the model is told, with the size, and gets no handle.
    text, receipt = rp.prepare_text('word. ' * 20000, tool_name='probe', **scope)
    assert receipt is None and 'NOT retained' in text and 'tr-' not in text
    assert 'encrypted storage unavailable' in text and '120,000 total characters' in text
    assert 'PRIVATE_SOURCE_OR_PATH' not in text
    assert len(attempts) == 2


def test_disabled_reader_never_retains(prepared, monkeypatch):
    rp, calls, scope = prepared
    monkeypatch.setattr(rp, 'reader_available', lambda tools:False)
    monkeypatch.setattr('app.utils.tool_result_sanitizer.MAX_CONTEXT_RESULT_CHARS', 100000)
    medium = 'word. ' * 2000
    text, receipt = rp.prepare_text(medium, tool_name='probe', **scope)
    assert receipt is None and text == medium and calls == []
    text, receipt = rp.prepare_text('word. ' * 20000, tool_name='probe', **scope)
    assert receipt is None and 'reader unavailable' in text and calls == []
    assert len(text) == 100000 and '120,000 total characters' in text


def test_mixed_resource_does_not_enter_text_store(prepared):
    rp, calls, scope = prepared
    mixed = {'content':[{'type':'text','text':'word. ' * 2000}, {'type':'resource','resource':{'text':'private'}}]}
    assert not rp.text_result(mixed)
    assert rp.prepare_raw_text_result(mixed, tool_name='probe', **scope) is None
    assert calls == []


def test_private_document_does_not_enter_alternate_store(prepared):
    rp, calls, scope = prepared
    result = {'content':'summary', '_document_display':'PRIVATE_BODY ' * 2000}
    assert rp.prepare_raw_text_result(result, tool_name='show_document', **scope) is None
    assert calls == []


@pytest.mark.parametrize('limit', [0, 1, 40, 300])
def test_tiny_cap_declines_before_retaining(prepared, monkeypatch, limit):
    rp, calls, scope = prepared
    monkeypatch.setattr('app.utils.tool_result_sanitizer.MAX_CONTEXT_RESULT_CHARS', limit)
    text, receipt = rp.prepare_text('word. ' * 20000, tool_name='probe', **scope)
    assert len(text) <= limit and receipt is None and calls == []


def test_large_live_budget_and_failure_budget(prepared, monkeypatch):
    rp, calls, scope = prepared
    monkeypatch.setattr('app.utils.tool_result_sanitizer.MAX_CONTEXT_RESULT_CHARS', 100000)
    source = 'word. ' * 20000
    live, receipt = rp.prepare_text(source, tool_name='probe', **scope)
    assert len(live) == 100000
    assert live == receipt['notice'] + source[:100000-len(receipt['notice'])]
    monkeypatch.setattr(rp, 'reader_available', lambda tools:False)
    failed, receipt = rp.prepare_text(source, tool_name='probe', **scope)
    assert len(failed) == 100000 and receipt is None and 'NOT retained' in failed
    assert failed.endswith(source[:100000-len(failed.split('\n', 1)[0])-1])


def test_normalization_failure_is_bounded_without_store(prepared, monkeypatch):
    rp, calls, scope = prepared
    def broken(*a, **k):
        raise RuntimeError('PRIVATE')
    monkeypatch.setattr('app.utils.tool_result_sanitizer.normalize_for_context', broken)
    monkeypatch.setattr('app.utils.tool_result_sanitizer.MAX_CONTEXT_RESULT_CHARS', 80)
    text, receipt = rp.prepare_text('word. '*20000, tool_name='probe', **scope)
    assert len(text) <= 80 and 'normalization unavailable' in text
    assert 'PRIVATE' not in text and receipt is None and calls == []


@pytest.mark.parametrize('tool', [
    SimpleNamespace(name='tool_result_read'), {'name':'tool_result_read'},
    {'type':'function', 'function':{'name':'mcp_tool_result_read'}},
    {'toolSpec':{'name':'tool_result_read'}}])
def test_reader_schema_shapes_and_effective_permissions(monkeypatch, tool):
    from app.utils import retained_result_presentation as rp
    from app.mcp import builtin_tools, permissions
    monkeypatch.setattr(builtin_tools, 'is_builtin_category_enabled', lambda c:True)
    config = {'defaults':{'tool':'disabled', 'server':'disabled'},
              'servers':{'builtin':{'permission':'disabled','tools':{
                  'tool_result_read':{'permission':'enabled'}}}}}
    monkeypatch.setattr(permissions, 'get_permissions_manager',
                        lambda:SimpleNamespace(get_permissions=lambda:config))
    assert rp.reader_available([tool])  # Matches actual builtin dispatch semantics.
    config['servers']['builtin']['tools']['tool_result_read']['permission'] = 'disabled'
    assert not rp.reader_available([tool])
    config['servers']['builtin']['tools'] = {}
    assert not rp.reader_available([tool])
    config['defaults']['tool'] = 'enabled'
    assert rp.reader_available([tool])
    assert not rp.reader_available([])
    monkeypatch.setattr(builtin_tools, 'is_builtin_category_enabled', lambda c:False)
    assert not rp.reader_available([tool])


@pytest.mark.parametrize('kind', ['small', 'medium', 'large', 'store-failure', 'no-reader',
                                  'raw', 'raw-image'])
def test_async_forms_give_the_sync_answer(prepared, monkeypatch, kind):
    # The async forms split prepare_text at the store write so only that step
    # runs on the store's pool.  The answer must be the one prepare_text gives.
    import asyncio
    rp, calls, scope = prepared
    fake = sys.modules['app.utils.tool_result_store']

    async def run_on_store_pool(fn, *args, **kwargs):
        return fn(*args, **kwargs)

    monkeypatch.setattr(fake, 'run_on_store_pool', run_on_store_pool, raising=False)
    monkeypatch.setattr('app.utils.tool_result_sanitizer.MAX_CONTEXT_RESULT_CHARS', 100000)
    if kind == 'store-failure':
        monkeypatch.setattr(fake, 'retain', lambda *a, **k: (_ for _ in ()).throw(OSError('PRIVATE')))
    if kind == 'no-reader':
        monkeypatch.setattr(rp, 'reader_available', lambda tools: False)
    text = {'small': 'ordinary answer', 'medium': 'word value. ' * 1000 + 'TAIL'}.get(kind, 'word. ' * 20000)
    if kind.startswith('raw'):
        result = ({'content': [{'type': 'text', 'text': text}]} if kind == 'raw'
                  else {'content': [{'type': 'image', 'source': {}}]})
        sync = rp.prepare_raw_text_result(result, tool_name='probe', **scope)
        live = asyncio.run(rp.prepare_raw_text_result_async(result, tool_name='probe', **scope))
    else:
        sync = rp.prepare_text(text, tool_name='probe', **scope)
        live = asyncio.run(rp.prepare_text_async(text, tool_name='probe', **scope))
    assert live == sync
    if kind in ('medium', 'large', 'raw'):
        assert sync[1]['handle'] in sync[0]          # the store step ran in both
        assert len(calls) == 2
    elif kind in ('store-failure', 'no-reader'):
        assert sync[1] is None and 'NOT retained' in sync[0] and 'PRIVATE' not in sync[0]
    elif kind == 'raw-image':
        assert sync is None
    else:
        assert sync == ('ordinary answer', None) and calls == []
