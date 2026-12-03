"""Acceptance via actual ChatStorage creation/update/delete and reader execution.
Absent product store fails explicitly; no skipped tests or copied implementation.
"""
import pytest


def api():
    try:
        from app.utils import tool_result_store
        from app.mcp.tools.tool_result_tools import ToolResultReadTool
    except ImportError:
        pytest.fail('Approved encrypted retained-result store/reader not installed in actual product')
    return tool_result_store, ToolResultReadTool


@pytest.mark.asyncio
async def test_fork_scope_is_snapshot_not_lazy_parent_access(isolated):
    store, Reader = api()
    from app.context import set_conversation_id
    from app.models.chat import ChatCreate
    from app.storage.chats import ChatStorage
    root, _ = isolated
    storage = ChatStorage(root.parent / 'home/projects/scope')
    parent = storage.create(ChatCreate(title='Parent'))
    set_conversation_id(parent.id)
    old = store.retain('OLD_VISIBLE', project_root=str(root), conversation_id=parent.id,
                       tool_use_id='first', tool_name='probe')
    child = {'id': 'fork-child', 'title': 'Fork', 'branchedFrom': parent.id,
             'lineageKind': 'fork', 'lastActiveAt': 4102444800000,
             'messages': [{'role':'assistant','content':old['handle']}]}
    storage._write_json(storage._chat_file(child['id']), child)
    future = store.retain('FUTURE_PRIVATE', project_root=str(root), conversation_id=parent.id,
                          tool_use_id='second', tool_name='probe')
    child['messages'].append({'role':'assistant', 'content':future['handle']})
    storage._write_json(storage._chat_file(child['id']), child)
    set_conversation_id(child['id'])
    # Tool response can be a bare payload or the same payload in one MCP text block.
    import json
    def payload(result):
        return json.loads(result['content'][0]['text']) if 'content' in result else result
    assert payload(await Reader().execute(handle=old['handle']))['text'] == 'OLD_VISIBLE'
    denied = await Reader().execute(handle=future['handle'], conversation_id=parent.id,
                                    _workspace_path=str(root))
    assert denied.get('error'), denied
    storage.delete(parent.id)
    assert payload(await Reader().execute(handle=old['handle']))['text'] == 'OLD_VISIBLE'
    set_conversation_id('unrelated')
    assert (await Reader().execute(handle=old['handle'], conversation_id=child['id'])).get('error')


def test_expiry_cleanup_uses_creation_not_read_time(isolated, monkeypatch):
    store, _ = api()
    from app.plugins import data_retention
    from types import SimpleNamespace
    root, _ = isolated
    now = store.time.time()
    monkeypatch.setattr(store.time, 'time', lambda: now)
    monkeypatch.setattr(data_retention, '_enforcer', SimpleNamespace(
        get_ttl_seconds=lambda category: 60,
        is_expired=lambda created, category: store.time.time() > created + 60))
    receipt = store.retain('EXPIRING', project_root=str(root), conversation_id='acceptance-owner',
                           tool_use_id='expire', tool_name='probe')
    monkeypatch.setattr(store.time, 'time', lambda: now + 59)
    assert store.read_page(receipt['handle'])['text'] == 'EXPIRING'
    monkeypatch.setattr(store.time, 'time', lambda: now + 61)
    store.cleanup()
    with pytest.raises(store.RetainedResultError):
        store.read_page(receipt['handle'])
    assert not list(store._root().glob('*/tr-*.json'))
