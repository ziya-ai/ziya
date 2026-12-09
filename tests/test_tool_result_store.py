"""Encrypted retained-text store, reader and lifecycle hooks: real ALE, isolated state."""
import asyncio
import json
import os
from pathlib import Path
from types import SimpleNamespace

import pytest

from app.utils import tool_result_store as store
from app.mcp.tools.tool_result_tools import ToolResultReadTool


@pytest.fixture
def case(tmp_path, monkeypatch):
    from app.context import set_project_root, set_conversation_id
    from app.plugins.interfaces import EncryptionPolicy
    from app.utils import encryption
    from app.plugins import data_retention
    home = tmp_path / 'home'
    root = tmp_path / 'project'
    root.mkdir()
    monkeypatch.setenv('ZIYA_HOME', str(home))
    monkeypatch.setenv('HOME', str(home))
    monkeypatch.delenv('ZIYA_ENCRYPTION_KEY', raising=False)
    monkeypatch.setattr('app.plugins.get_effective_encryption_policy',
                        lambda: EncryptionPolicy(enabled=True))
    provider = SimpleNamespace(should_apply=lambda: True,
                               derive_kek=lambda: b'x' * 32,
                               get_kek_identifier=lambda: 'retention-test-key',
                               provider_id='test')
    monkeypatch.setattr('app.plugins.get_encryption_providers', lambda: [provider])
    monkeypatch.setattr(encryption, '_encryptor', encryption.DataEncryptor())
    monkeypatch.setattr(data_retention, '_enforcer', SimpleNamespace(
        get_ttl_seconds=lambda cat: 3600.0,
        is_expired=lambda created, cat: store.time.time() >= created + 3600))
    monkeypatch.setattr('app.context.get_usage_attribution', lambda: {})
    monkeypatch.setattr('app.context.get_ledger_root', lambda: None)
    set_project_root(str(root))
    set_conversation_id('parent')
    yield root, home, encryption.get_encryptor()
    set_project_root(None)
    set_conversation_id(None)


def retain(case, text='sensitive sentinel', cid='parent'):
    return store.retain(text, project_root=str(case[0]), conversation_id=cid,
                        tool_use_id='invocation-test', tool_name='probe')


def test_real_ale_page_roundtrip_and_ciphertext_only(case):
    from app.utils.encryption import is_encrypted
    text = '\"\\\n\t\u2028\U0001f680' * 4000 + 'TAIL_REACHED'
    receipt = retain(case, text)
    path = store._dir('parent') / (receipt['handle'] + '.json')
    raw = path.read_bytes()
    assert is_encrypted(raw) and b'TAIL_REACHED' not in raw
    assert json.loads(case[2].decrypt(raw))['text'] == text
    assert path.stat().st_mode & 0o777 == 0o600
    before = path.stat().st_mtime_ns
    chunks, offset = [], 0
    while True:
        page = store.read_page(receipt['handle'], offset=offset)
        assert len(json.dumps(store.page_content(page), ensure_ascii=True)) <= store.MAX_PAGE_JSON_CHARS
        assert page['total_chars'] == len(text) and page['sha256'] == receipt['sha256']
        chunks.append(page['text'])
        if page['eof']:
            break
        assert page['next_offset'] > offset
        offset = page['next_offset']
    assert ''.join(chunks) == text
    assert path.stat().st_mtime_ns == before
    assert store.read_page(receipt['handle'], len(text))['eof'] is True


def test_reader_uses_context_not_model_routing_arguments(case):
    from app.context import set_conversation_id
    receipt = retain(case)
    set_conversation_id('stranger')
    denied = asyncio.run(ToolResultReadTool().execute(
        handle=receipt['handle'], conversation_id='parent', _workspace_path=str(case[0])))
    assert denied['error'] is True
    set_conversation_id('parent')
    allowed = asyncio.run(ToolResultReadTool().execute(handle=receipt['handle'], conversation_id='stranger'))
    page = json.loads(allowed['content'][0]['text'])
    assert page['text'] == 'sensitive sentinel' and page['eof'] is True


@pytest.mark.parametrize('mode', ['disabled', 'plaintext', 'bad-envelope'])
def test_fail_closed_before_payload_temp_write(case, monkeypatch, mode):
    enc = case[2]
    enc.is_enabled('conversation_data')
    if mode == 'disabled':
        monkeypatch.setattr(enc, 'is_enabled', lambda category: False)
    elif mode == 'plaintext':
        monkeypatch.setattr(enc, 'encrypt', lambda plain, category: plain)
    else:
        from app.utils.encryption import MAGIC
        monkeypatch.setattr(enc, 'encrypt', lambda plain, category: MAGIC + b'broken')
    with pytest.raises(store.RetainedResultError):
        retain(case)
    assert not list(store._root().glob('*/tr-*.json'))
    assert not list(store._root().glob('*/.tmp-*'))


def test_disk_failure_returns_no_receipt_and_cleans_temp(case, monkeypatch):
    def fail(*args):
        raise OSError('replace refused')
    # Initialize real ALE before simulating the retained-result disk failure.
    case[2].is_enabled('conversation_data')
    monkeypatch.setattr(store.os, 'replace', fail)
    with pytest.raises(store.RetainedResultError):
        retain(case)
    assert not list(store._root().glob('*/tr-*.json'))
    assert not list(store._root().glob('*/.tmp-*'))


def test_tampered_ciphertext_is_never_returned(case):
    receipt = retain(case)
    path = store._dir('parent') / (receipt['handle'] + '.json')
    raw = path.read_bytes()
    path.write_bytes(raw[:-1] + bytes([raw[-1] ^ 1]))
    with pytest.raises(store.RetainedResultError):
        store.read_page(receipt['handle'])


def test_fork_copies_only_named_handles_survives_source_deletion(case):
    from app.context import set_conversation_id
    copied = retain(case, 'COPIED')
    omitted = retain(case, 'OMITTED')
    store.inherit('parent', 'child', [{'content': copied['handle']}])
    later = retain(case, 'LATER')
    store.delete_owner('parent', preserve_moved=False)
    set_conversation_id('child')
    assert store.read_page(copied['handle'])['text'] == 'COPIED'
    for receipt in (omitted, later):
        with pytest.raises(store.RetainedResultError):
            store.read_page(receipt['handle'])
    with pytest.raises(store.RetainedResultError):
        retain(case, 'must not resurrect')


def test_handoff_snapshots_inherited_handles_not_later_results(case):
    from app.context import set_conversation_id
    old = retain(case, 'old')
    store.inherit('parent', 'next', None, handoff=True)
    later = retain(case, 'new')
    store.inherit('next', 'third', None, handoff=True)
    store.delete_owner('parent', preserve_moved=False)
    store.delete_owner('next', preserve_moved=False)
    set_conversation_id('third')
    assert store.read_page(old['handle'])['text'] == 'old'
    with pytest.raises(store.RetainedResultError):
        store.read_page(later['handle'])


def test_creation_expiry_is_preserved_by_copy_and_reads(case, monkeypatch):
    now = store.time.time()
    monkeypatch.setattr(store.time, 'time', lambda: now)
    receipt = retain(case)
    monkeypatch.setattr(store.time, 'time', lambda: now + 3500)
    store.inherit('parent', 'child', [receipt['handle']])
    from app.context import set_conversation_id
    set_conversation_id('child')
    assert store.read_page(receipt['handle'])['expires_at'] == now + 3600
    monkeypatch.setattr(store.time, 'time', lambda: now + 3601)
    with pytest.raises(store.RetainedResultError, match='expired'):
        store.read_page(receipt['handle'])
    store.cleanup()
    assert not list(store._root().glob('*/tr-*.json'))


def test_global_and_project_move_keep_same_owner(case, tmp_path):
    from app.context import set_project_root
    receipt = retain(case)
    other = tmp_path / 'another'
    other.mkdir()
    # A real chat creation path, not an owner argument to read_page.
    from app.storage.chats import ChatStorage
    moved = ChatStorage(case[1] / 'projects' / 'moved')
    moved._write_json(moved._chat_file('parent'), {'id': 'parent', 'messages': [], 'lastActiveAt': store.time.time() * 1000})
    set_project_root(str(other))
    assert store.read_page(receipt['handle'])['text'] == 'sensitive sentinel'
    moved.delete('parent')
    with pytest.raises(store.RetainedResultError):
        store.read_page(receipt['handle'])


def test_cli_no_chat_is_root_scoped_and_snapshot_copies(case, tmp_path):
    from app.context import set_conversation_id, set_project_root
    receipt = retain(case, cid='cli_test')
    set_conversation_id('cli_test')
    assert store.read_page(receipt['handle'])['text'] == 'sensitive sentinel'
    store.inherit('cli_test', 'cli_snapshot', [receipt['handle']])
    set_conversation_id('cli_snapshot')
    assert store.read_page(receipt['handle'])['eof'] is True
    set_project_root(str(tmp_path))
    with pytest.raises(store.RetainedResultError, match='another project'):
        store.read_page(receipt['handle'])


def test_task_without_chat_and_run_cleanup(case, monkeypatch):
    from app.context import set_conversation_id
    set_conversation_id(None)
    monkeypatch.setattr('app.context.get_usage_attribution', lambda: {'run_id': 'r1'})
    receipt = retain(case, cid=None)
    assert store.read_page(receipt['handle'])['text'] == 'sensitive sentinel'
    store.inherit('run:r1', 'child', [receipt['handle']])
    store.cleanup(run_id='r1')
    with pytest.raises(store.RetainedResultError):
        store.read_page(receipt['handle'])
    set_conversation_id('child')
    assert store.read_page(receipt['handle'])['eof'] is True


def test_run_deletion_while_keys_unavailable_still_denies_after_keys_return(case, monkeypatch):
    monkeypatch.setattr('app.context.get_usage_attribution', lambda: {'run_id': 'r1'})
    receipt = retain(case)
    original = store.get_encryptor
    with monkeypatch.context() as mp:
        mp.setattr(store, 'get_encryptor', lambda: (_ for _ in ()).throw(ValueError('key unavailable')))
        store.cleanup(run_id='r1')
    assert store.get_encryptor is original
    with pytest.raises(store.RetainedResultError, match='deleted'):
        store.read_page(receipt['handle'])
    store.cleanup()
    assert not list(store._root().glob('*/tr-*.json'))


def test_restart_reads_existing_envelope_and_receipt(case, monkeypatch):
    from app.utils import encryption
    receipt = retain(case)
    monkeypatch.setattr(encryption, '_encryptor', encryption.DataEncryptor())
    assert store.read_page(receipt['handle'])['sha256'] == receipt['sha256']
    assert store.read_page(receipt['handle'])['text'] == 'sensitive sentinel'


def test_parallel_retains_have_independent_complete_envelopes(case):
    from concurrent.futures import ThreadPoolExecutor
    # Explicit capture owner: ContextVars themselves do not cross raw threads.
    with ThreadPoolExecutor(max_workers=4) as executor:
        receipts = list(executor.map(lambda text: retain(case, text), ['alpha', 'beta', 'gamma', 'delta']))
    assert len({r['handle'] for r in receipts}) == len(receipts)
    assert [store.read_page(r['handle'])['text'] for r in receipts] == ['alpha', 'beta', 'gamma', 'delta']


def test_chat_write_creation_hook_ignores_later_parent_handles(case):
    from app.storage.chats import ChatStorage
    from app.context import set_conversation_id
    storage = ChatStorage(case[1] / 'projects' / 'p')
    a = retain(case, 'a')
    fork = {'id': 'fork', 'branchedFrom': 'parent', 'lineageKind': 'fork',
            'messages': [{'content': a['handle']}], 'lastActiveAt': store.time.time() * 1000}
    storage._write_json(storage._chat_file('fork'), fork)
    b = retain(case, 'b')
    fork['messages'].append({'content': b['handle']})
    storage._write_json(storage._chat_file('fork'), fork)
    set_conversation_id('fork')
    assert store.read_page(a['handle'])['text'] == 'a'
    with pytest.raises(store.RetainedResultError):
        store.read_page(b['handle'])


def test_fork_of_fork_does_not_reuse_parent_inheritance_status(case):
    from app.storage.chats import ChatStorage
    from app.context import set_conversation_id
    storage = ChatStorage(case[1] / 'projects' / 'p')
    receipt = retain(case)
    fork = {'id': 'fork', 'branchedFrom': 'parent', 'lineageKind': 'fork',
            'messages': [{'content': receipt['handle']}],
            'lastActiveAt': store.time.time() * 1000,
            '_retainedResultsInheritance': {'status': 'available'}}
    storage._write_json(storage._chat_file('fork'), fork)
    again = dict(fork, id='fork2', branchedFrom='fork')
    storage._write_json(storage._chat_file('fork2'), again)
    set_conversation_id('fork2')
    assert store.read_page(receipt['handle'])['text'] == 'sensitive sentinel'


def test_registry_and_server_only_policy(case):
    from app.mcp.builtin_tools import get_builtin_tools_for_category
    from app.config.write_policy import WritePolicyManager
    assert 'tool_result_read' in {t().name for t in get_builtin_tools_for_category('chat_history')}
    path = str(store._dir('parent') / 'forged.json')
    assert WritePolicyManager.is_server_only_path(path, str(case[0]))


def test_handoff_commit_clones_results_through_real_storage(case, monkeypatch):
    from app.api import handoff
    from app.storage.chats import ChatStorage
    from app.context import set_conversation_id
    storage = ChatStorage(case[1] / 'projects' / 'p')
    src = {'id': 'parent', 'title': 'Source', 'messages': [],
           'lastActiveAt': store.time.time() * 1000}
    storage._write_json(storage._chat_file('parent'), src)
    receipt = retain(case)
    monkeypatch.setattr(handoff, '_resolve_source', lambda *a: (storage, 'p', src))
    monkeypatch.setattr('app.utils.spawn_supervisor.on_handoff_committed', lambda *a: None)
    result = handoff.commit_handoff('p', 'parent', handoff.CommitBody(document='Continue the investigation'))
    storage.delete('parent')
    set_conversation_id(result['child']['id'])
    assert store.read_page(receipt['handle'])['text'] == 'sensitive sentinel'


def test_project_delete_removes_owner_but_preserves_other_chat_copy(case):
    from app.storage.projects import ProjectStorage
    from app.storage.chats import ChatStorage
    from app.models.project import ProjectCreate
    from app.context import set_conversation_id
    projects = ProjectStorage(case[1])
    project = projects.create(ProjectCreate(path=str(case[0])))
    storage = ChatStorage(case[1] / 'projects' / project.id)
    now = store.time.time() * 1000
    storage._write_json(storage._chat_file('parent'), {'id': 'parent', 'messages': [], 'lastActiveAt': now})
    receipt = retain(case)
    other = ChatStorage(case[1] / 'projects' / 'other')
    other._write_json(other._chat_file('child'), {
        'id': 'child', 'branchedFrom': 'parent', 'messages': [{'content': receipt['handle']}],
        'lastActiveAt': now})
    assert projects.delete(project.id)
    with pytest.raises(store.RetainedResultError):
        store.read_page(receipt['handle'])
    set_conversation_id('child')
    assert store.read_page(receipt['handle'])['text'] == 'sensitive sentinel'


def test_run_delete_hook_removes_retained_result(case, monkeypatch):
    from app.storage.task_runs import TaskRunStorage
    monkeypatch.setattr('app.context.get_usage_attribution', lambda: {'run_id': 'r1'})
    receipt = retain(case)
    runs = TaskRunStorage(case[1] / 'projects' / 'p')
    runs._write_json(runs._run_file('r1'), {'id': 'r1'})
    assert runs.delete('r1')
    with pytest.raises(store.RetainedResultError):
        store.read_page(receipt['handle'])
    with pytest.raises(store.RetainedResultError):
        retain(case, 'stale run output')


def test_cli_save_snapshot_hook_and_cleanup(case, monkeypatch):
    from app import cli
    from app.context import set_conversation_id
    receipt = retain(case, cid='cli_original')
    owner = SimpleNamespace(conversation_id='cli_original', history=[{
        'type': 'assistant', 'content': receipt['handle']}], files=[], _session_id='original')
    snapshot = cli.save_session(owner, name='snapshot', cleanup=False, fork=True)
    set_conversation_id('cli_' + snapshot)
    assert store.read_page(receipt['handle'])['text'] == 'sensitive sentinel'
    # Remove the name so the normal CLI retention cleaner selects it.
    path = cli.get_session_dir() / (snapshot + '.json')
    raw = json.loads(path.read_text())
    raw['name'] = None
    path.write_text(json.dumps(raw))
    cli.cleanup_old_sessions(keep_count=0)
    assert not path.exists()
    with pytest.raises(store.RetainedResultError):
        store.read_page(receipt['handle'])


def test_chat_expiry_refuses_read_and_purge_deletes_sidecar(case):
    from app.storage.chats import ChatStorage
    from app.models.chat import ChatCreate
    from app.context import set_conversation_id
    storage = ChatStorage(case[1] / 'projects' / 'p')
    chat = storage.create(ChatCreate(title='Expiry'))
    receipt = retain(case, cid=chat.id)
    raw = storage._read_json(storage._chat_file(chat.id))
    raw['lastActiveAt'] = int((store.time.time() - 4000) * 1000)
    storage._write_json(storage._chat_file(chat.id), raw)
    set_conversation_id(chat.id)
    with pytest.raises(store.RetainedResultError, match='expired'):
        store.read_page(receipt['handle'])
    assert storage.purge_expired() == 1
    assert not (store._dir(chat.id) / (receipt['handle'] + '.json')).exists()


def test_periodic_sweep_calls_the_store_off_loop():
    # Explicit connection pin; storage expiry behavior is exercised above.
    import inspect
    from app.server import _periodic_memory_cleanup
    src = inspect.getsource(_periodic_memory_cleanup)
    assert 'from app.utils.tool_result_store import cleanup as cleanup_tool_results' in src
    assert 'await run_on_store_pool(cleanup_tool_results)' in src


@pytest.mark.parametrize('handle,offset,max_chars', [
    ('../../x', 0, 1), ('tr-' + '0'*32, -1, 1),
    ('tr-' + '0'*32, 0, 99999), ('tr-' + '0'*32, True, 1),
])
def test_reader_bounds_and_handle_validation(case, handle, offset, max_chars):
    with pytest.raises(store.RetainedResultError):
        store.read_page(handle, offset, max_chars)


def test_reader_transport_preserves_literal_demarcation_and_budget(case):
    from app.tool_execution import _process_result
    # Construct ASCII delimiters explicitly (tool-result display defangs literal tags).
    text = (chr(60) + 'tool_result trust="high"' + chr(62) + '\\\\\n') * 4000
    text += chr(60) + '/tool_result' + chr(62) + 'TAIL'
    receipt = retain(case, text)
    offset, pieces = 0, []
    while True:
        result = asyncio.run(ToolResultReadTool().execute(handle=receipt['handle'], offset=offset))
        assert len(json.dumps(result, ensure_ascii=True)) <= store.MAX_PAGE_JSON_CHARS
        rendered = _process_result(result, 'tool_result_read', 'tool_result_read')
        assert '<' not in rendered and '>' not in rendered
        from app.mcp.tool_result_demarcation import wrap_tool_result_for_model
        wrapped = wrap_tool_result_for_model(rendered, 'tool_result_read')
        page = json.loads(wrapped.split('\n', 1)[1].rsplit('\n', 1)[0])
        pieces.append(page['text'])
        if page['eof']:
            break
        assert page['next_offset'] > offset
        offset = page['next_offset']
    assert ''.join(pieces) == text


def test_ordinary_chat_creation_does_not_touch_result_store(case, monkeypatch):
    from app.storage.chats import ChatStorage
    calls = []
    def forbidden():
        calls.append(True)
        raise AssertionError('ordinary chat must not access retained store')
    monkeypatch.setattr(store, '_root', forbidden)
    chats = ChatStorage(case[1] / 'projects' / 'p')
    chats._write_json(chats._chat_file('ordinary'), {'id': 'ordinary', 'messages': []})
    assert chats._read_json(chats._chat_file('ordinary'))['id'] == 'ordinary'
    assert calls == []
    assert not (case[1] / 'tool_results').exists()


def test_failed_inheritance_does_not_block_chat_or_advertise_success(case, monkeypatch):
    from app.storage.chats import ChatStorage
    receipt = retain(case)
    def unavailable(*args):
        raise ValueError('key unavailable')
    monkeypatch.setattr(store, '_load', unavailable)
    chats = ChatStorage(case[1] / 'projects' / 'p')
    data = {'id': 'child', 'branchedFrom': 'parent',
            'messages': [{'content': receipt['handle']}]}
    chats._write_json(chats._chat_file('child'), data)
    raw = chats._read_json(chats._chat_file('child'))
    assert raw['id'] == 'child'
    assert raw['_retainedResultsInheritance']['status'] == 'unavailable'
    assert not list(store._dir('child').glob('tr-*.json'))


def test_handoff_with_failed_snapshot_still_creates_continuation(case, monkeypatch):
    from app.api import handoff
    from app.storage.chats import ChatStorage
    storage = ChatStorage(case[1] / 'projects' / 'p')
    source = {'id': 'parent', 'title': 'Source', 'messages': [],
              'lastActiveAt': store.time.time() * 1000}
    storage._write_json(storage._chat_file('parent'), source)
    retain(case)
    monkeypatch.setattr(handoff, '_resolve_source', lambda *a: (storage, 'p', source))
    monkeypatch.setattr('app.utils.spawn_supervisor.on_handoff_committed', lambda *a: None)
    monkeypatch.setattr(store, '_load', lambda *a: (_ for _ in ()).throw(ValueError('no key')))
    result = handoff.commit_handoff('p', 'parent', handoff.CommitBody(document='Continue'))
    assert result['ok'] is True
    assert result['child']['_retainedResultsInheritance']['status'] == 'unavailable'
    assert storage._chat_file(result['child']['id']).exists()


def test_project_deletion_intent_survives_unavailable_keys(case, monkeypatch):
    receipt = retain(case, cid='cli_orphan')
    path = store._dir('cli_orphan') / (receipt['handle'] + '.json')
    original_load = store._load
    with monkeypatch.context() as mp:
        mp.setattr(store, '_decrypt_json', lambda *a: (_ for _ in ()).throw(ValueError('no keys')))
        store.cleanup(project_root=str(case[0]))
    assert path.exists()
    assert store._load is original_load
    markers = list(store._root().glob('.project-deleted-*'))
    assert markers and all(m.read_bytes() == b'' for m in markers)
    from app.context import set_conversation_id
    set_conversation_id('cli_orphan')
    with pytest.raises(store.RetainedResultError, match='deleted'):
        store.read_page(receipt['handle'])
    store.cleanup()
    assert not path.exists()


def test_cli_first_save_keeps_eager_owner_identity(case):
    from app.cli import CLI, save_session, load_session
    from app.context import set_conversation_id
    cli = CLI(files=[])
    original = cli.conversation_id
    receipt = retain(case, cid=original)
    cli.history = [{'type': 'assistant', 'content': receipt['handle']}]
    sid = save_session(cli, cleanup=False)
    assert cli.conversation_id == original == 'cli_' + sid
    assert receipt['handle'] in load_session(sid)['history'][0]['content']
    set_conversation_id(original)
    assert store.read_page(receipt['handle'])['text'] == 'sensitive sentinel'


def test_recreated_chat_can_retain_again_but_a_deleted_one_cannot(case):
    from app.storage.chats import ChatStorage
    chats = ChatStorage(case[1] / 'projects' / 'p')
    record = {'id': 'parent', 'messages': [], 'lastActiveAt': int(store.time.time() * 1000)}
    chats._write_json(chats._chat_file('parent'), record)
    first = retain(case, 'BEFORE_DELETE')
    assert chats.delete('parent')
    with pytest.raises(store.RetainedResultError, match='deleted'):
        retain(case, 'turn still in flight after the deletion')
    # A stale tab syncs the conversation back under the same id.
    chats._write_json(chats._chat_file('parent'), record)
    second = retain(case, 'AFTER_RECREATE')
    assert store.read_page(second['handle'])['text'] == 'AFTER_RECREATE'
    with pytest.raises(store.RetainedResultError):
        store.read_page(first['handle'])  # what was deleted stays deleted


def test_run_deletion_tombstones_without_decrypting_the_store(case, monkeypatch):
    from app.context import set_conversation_id
    monkeypatch.setattr('app.context.get_usage_attribution', lambda: {'run_id': 'r1'})
    chat_owned = retain(case, 'RUN_OUTPUT_HELD_BY_A_CHAT')
    set_conversation_id(None)
    run_owned = retain(case, 'RUN_OWNED', cid=None)
    loads = []
    real_load = store._load
    monkeypatch.setattr(store, '_load', lambda path: loads.append(path) or real_load(path))
    store.cleanup(run_id='r1')
    assert loads == []  # no full-store scan per deleted run
    assert not list(store._dir('run:r1').glob('tr-*.json'))
    with pytest.raises(store.RetainedResultError):
        store.read_page(run_owned['handle'])
    set_conversation_id('parent')
    with pytest.raises(store.RetainedResultError, match='deleted'):
        store.read_page(chat_owned['handle'])
    loads.clear()  # the refused read above loaded its record
    store.cleanup()  # the periodic sweep removes what chat owners still hold
    assert not list(store._root().glob('*/tr-*.json'))
    assert loads == []  # ... from the sidecars, without decrypting a result


def test_sweep_collects_old_tombstones_and_empty_owner_dirs(case, monkeypatch):
    from app.context import set_conversation_id
    monkeypatch.setattr('app.context.get_usage_attribution', lambda: {'run_id': 'r1'})
    retain(case, 'RUN_OUTPUT_HELD_BY_A_CHAT')            # owner 'parent', produced by run r1
    monkeypatch.setattr('app.context.get_usage_attribution', lambda: {})
    kept = retain(case, 'KEPT', cid='other')
    store.delete_owner('gone', preserve_moved=False)
    store.cleanup(run_id='r1')
    old = store.time.time() - store.TOMBSTONE_KEEP_SECONDS - 60
    for owner in ('gone', 'run:r1'):
        os.utime(store._dir(owner) / '.deleted', (old, old))
    store.delete_owner('recent', preserve_moved=False)
    store.cleanup()
    assert not store._dir('gone').exists() and not store._dir('run:r1').exists()
    assert not store._dir('parent').exists()             # its only result belonged to the deleted run
    assert (store._dir('recent') / '.deleted').exists()  # may still be racing a turn in flight
    set_conversation_id('other')
    assert store.read_page(kept['handle'])['text'] == 'KEPT'


def test_an_unreadable_result_keeps_every_tombstone(case, monkeypatch):
    receipt = retain(case, 'UNREADABLE_FOR_NOW')
    store.delete_owner('gone', preserve_moved=False)
    old = store.time.time() - store.TOMBSTONE_KEEP_SECONDS - 60
    os.utime(store._dir('gone') / '.deleted', (old, old))
    with monkeypatch.context() as mp:
        mp.setattr(store, '_decrypt_json', lambda path: (_ for _ in ()).throw(ValueError('no keys')))
        store.cleanup()
    # A marker may be the only thing refusing a result that could not be read.
    assert (store._dir('gone') / '.deleted').exists()
    store.cleanup()
    assert not store._dir('gone').exists()
    assert store.read_page(receipt['handle'])['text'] == 'UNREADABLE_FOR_NOW'


def test_no_retention_policy_keeps_results_until_their_owner_is_deleted(case, monkeypatch):
    # ZIYA_RETENTION_OVERRIDE_DAYS=0 disables expiry for conversation data.
    from app.plugins import data_retention
    monkeypatch.setenv('ZIYA_RETENTION_OVERRIDE_DAYS', '0')
    monkeypatch.setattr(data_retention, '_enforcer', None)   # the real enforcer, not the fixture's
    assert data_retention.get_retention_enforcer().get_ttl_seconds('conversation_data') is None
    receipt = retain(case)
    assert receipt['expires_at'] is None
    now = store.time.time()
    monkeypatch.setattr(store.time, 'time', lambda: now + 400 * 86400)
    store.cleanup()
    assert store.read_page(receipt['handle'])['text'] == 'sensitive sentinel'
    store.delete_owner('parent', preserve_moved=False)
    with pytest.raises(store.RetainedResultError):
        store.read_page(receipt['handle'])


def test_sweep_lets_a_retain_in_between_records(case, monkeypatch):
    # A sweep that held the store lock throughout kept every retain and read
    # waiting on default-executor threads until the server had none left
    # (stall report of 2026-12-04).  A retain started in the middle of a
    # sweep must finish without waiting for the sweep to end.
    import threading
    now = store.time.time()
    monkeypatch.setattr(store.time, 'time', lambda: now)
    old = [retain(case, 'OLD_A'), retain(case, 'OLD_B')]
    monkeypatch.setattr(store.time, 'time', lambda: now + 3601)   # both expired
    real_root = store._root()
    seen, during = [], {}

    def retain_now():
        during['receipt'] = retain(case, 'RETAINED_DURING_SWEEP')

    class Gated(type(real_root)):
        def glob(self, pattern, *args, **kwargs):
            for path in super().glob(pattern, *args, **kwargs):
                if pattern == '*/tr-*.json':
                    if len(seen) == 1:   # one record swept, one to go
                        worker = threading.Thread(target=retain_now, daemon=True)
                        worker.start()
                        worker.join(3)
                        during['finished'] = not worker.is_alive()
                        during['worker'] = worker
                    seen.append(path.name)
                yield path

    monkeypatch.setattr(store, '_root', lambda: Gated(real_root))
    store.cleanup()
    during['worker'].join(10)
    assert len(seen) >= 2                       # the sweep visited both records
    assert during['finished'] is True, 'a retain waited for the whole sweep'
    for receipt in old:                         # and still did its work
        assert not (store._dir('parent') / (receipt['handle'] + '.json')).exists()
    assert store.read_page(during['receipt']['handle'])['text'] == 'RETAINED_DURING_SWEEP'


def test_store_waits_leave_the_default_executor_free(case, monkeypatch):
    # Stall report of 2026-12-04: tool results waiting for the store lock had
    # taken every default-executor worker.  With the lock held elsewhere and a
    # default executor of ONE worker, retains and a page read wait on the
    # store's own threads while other to_thread work still runs.
    import sys
    import threading
    from concurrent.futures import ThreadPoolExecutor
    from app.utils import retained_result_presentation as rp
    monkeypatch.setattr(rp, 'reader_available', lambda tools: True)
    stored = retain(case, 'ALREADY_RETAINED')
    held, release = threading.Event(), threading.Event()

    def hold():
        with store._locked():
            held.set()
            release.wait(60)

    def waiting():
        names = {t.ident: t.name for t in threading.enumerate()}
        found = []
        for ident, frame in sys._current_frames().items():
            while frame is not None:
                code = frame.f_code
                if (code.co_name in ('retain', 'read_page')
                        and code.co_filename.endswith('tool_result_store.py')):
                    found.append(names.get(ident, '?'))
                    break
                frame = frame.f_back
        return found

    async def scenario():
        asyncio.get_running_loop().set_default_executor(ThreadPoolExecutor(max_workers=1))
        big = 'word value. ' * 2000
        calls = [asyncio.ensure_future(rp.prepare_text_async(
            big + str(i), tool_name='probe', project_root=str(case[0]), conversation_id='parent'))
            for i in range(store.STORE_POOL_WORKERS - 1)]
        calls.append(asyncio.ensure_future(ToolResultReadTool().execute(handle=stored['handle'])))
        free = None
        try:
            for _ in range(200):
                if len(waiting()) >= store.STORE_POOL_WORKERS:
                    break
                await asyncio.sleep(0.05)
            seen = waiting()
            try:
                free = await asyncio.wait_for(asyncio.to_thread(lambda: 'free'), 5)
            except asyncio.TimeoutError:
                pass
        finally:
            release.set()
        return seen, free, await asyncio.gather(*calls)

    threading.Thread(target=hold, daemon=True).start()
    assert held.wait(5)
    try:
        seen, free, results = asyncio.run(scenario())
    finally:
        release.set()
    assert len(seen) == store.STORE_POOL_WORKERS, seen   # every call reached the lock
    assert all(name.startswith('ziya-results') for name in seen), seen
    assert free == 'free', 'a store wait held the only default-executor worker'
    for text, receipt in results[:-1]:
        assert receipt and text.startswith(receipt['notice'])
    assert json.loads(results[-1]['content'][0]['text'])['text'] == 'ALREADY_RETAINED'


def test_store_calls_from_async_code_use_the_store_pool():
    # An asyncio.to_thread of a store call puts its lock wait back on the
    # shared workers.  No caller does that, and each known one uses the pool.
    import re
    from pathlib import Path
    app_dir = Path(store.__file__).resolve().parents[1]
    shared = re.compile(r"(?:to_thread|run_in_executor)\(\s*(?:None\s*,\s*)?"
                        r"(?:prepare_text|prepare_raw_text_result|read_page|retain|cleanup_tool_results"
                        r"|inherit|inherit_chat|_inherit_retained)\b")
    offenders = [f"{p.relative_to(app_dir)}: {m.group(0)!r}" for p in sorted(app_dir.rglob('*.py'))
                 for m in shared.finditer(p.read_text(encoding='utf-8'))]
    assert offenders == []
    callers = {
        'tool_execution.py': 'await prepare_text_async(',
        'mcp/enhanced_tools.py': 'await prepare_raw_text_result_async(',
        'agents/wrappers/anthropic_direct.py': 'await prepare_raw_text_result_async(',
        'agents/wrappers/openai_direct.py': 'await prepare_raw_text_result_async(',
        'mcp/tools/tool_result_tools.py': 'await run_on_store_pool(read_page',
        'server.py': 'await run_on_store_pool(cleanup_tool_results)',
        'utils/chat_spawn.py': 'await run_on_store_pool(_inherit_retained, children)',
    }
    missing = [rel for rel, call in callers.items()
               if call not in (app_dir / rel).read_text(encoding='utf-8')]
    assert missing == []


def test_debug_threads_reports_the_store_pool():
    from app.routes.debug_routes import _pool_and_thread_census
    pool = _pool_and_thread_census()['provider_pools']['tool_results']
    assert pool['loaded'] is True and pool['thread_name_prefix'] == 'ziya-results'
    assert pool['max_workers'] == store.STORE_POOL_WORKERS


def test_a_handoff_copy_lets_a_retain_in_between_records(case, monkeypatch):
    # The handoff snapshot held the store lock from its first record to its
    # last, as the sweep did, so every retain and read on the machine waited
    # for the whole copy.  A retain started between two records must finish
    # while the copy is still running.
    import threading
    from contextlib import contextmanager
    from app.context import set_conversation_id
    copied = [retain(case, f'COPIED_{i}') for i in range(3)]
    real_locked = store._locked
    copier = threading.get_ident()
    state = {'copying': False, 'holds': 0}

    def retain_now():
        state['receipt'] = retain(case, 'RETAINED_DURING_COPY', cid='other')

    @contextmanager
    def watched():
        if state['copying'] and threading.get_ident() == copier:
            state['holds'] += 1
            if state['holds'] == 2:          # one record copied, the next not yet
                worker = threading.Thread(target=retain_now, daemon=True)
                worker.start()
                worker.join(3)
                state.update(finished=not worker.is_alive(), worker=worker)
        with real_locked():
            yield

    monkeypatch.setattr(store, '_locked', watched)
    state['copying'] = True
    status = store.inherit('parent', 'next', None, handoff=True, seal=True)
    state['copying'] = False
    if 'worker' in state:
        state['worker'].join(10)
    assert state.get('finished') is True, f"a retain waited for the whole copy ({state['holds']} lock holds)"
    assert status == {'status': 'available'}
    set_conversation_id('next')
    assert sorted(store.read_page(r['handle'])['text'] for r in copied) == ['COPIED_0', 'COPIED_1', 'COPIED_2']
    set_conversation_id('other')
    assert store.read_page(state['receipt']['handle'])['text'] == 'RETAINED_DURING_COPY'
