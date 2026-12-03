"""Final review gates; only actual product imports, never proposal copies."""
import json
import pytest

from .test_scope_lifecycle import api


def test_plain_chat_creation_does_not_require_result_store(isolated, monkeypatch):
    store, _ = api()
    from app.models.chat import ChatCreate
    from app.storage.chats import ChatStorage
    root, _ = isolated
    storage = ChatStorage(root.parent / 'home/projects/plain')
    def unavailable():
        raise OSError('retained-result directory unavailable')
    monkeypatch.setattr(store, '_root', unavailable)
    chat = storage.create(ChatCreate(title='ordinary chat'))
    assert storage.get(chat.id).title == 'ordinary chat'


def test_fork_creation_survives_unavailable_retention_keys(isolated, monkeypatch):
    store, _ = api()
    from app.models.chat import ChatCreate
    from app.storage.chats import ChatStorage
    root, encryptor = isolated
    storage = ChatStorage(root.parent / 'home/projects/fork-failure')
    parent = storage.create(ChatCreate(title='source'))
    receipt = store.retain('KEY_UNAVAILABLE_PAYLOAD', project_root=str(root),
                           conversation_id=parent.id, tool_use_id='first', tool_name='probe')
    def unavailable(payload):
        raise ValueError('key unavailable')
    # Only retained-result decrypt is unavailable; the real ChatStorage still
    # uses the installed encryptor, so this isolates the ancillary subsystem.
    class BrokenReader:
        def decrypt(self, payload):
            return unavailable(payload)
    monkeypatch.setattr(store, 'get_encryptor', lambda: BrokenReader())
    fork = {'id':'failure-fork', 'title':'fork', 'branchedFrom':parent.id,
            'lineageKind':'fork', 'lastActiveAt':4102444800000,
            'messages':[{'role':'assistant','content':receipt['handle']}]}
    storage._write_json(storage._chat_file(fork['id']), fork)
    assert storage._read_json(storage._chat_file(fork['id']))['title'] == 'fork'
    # Restored keys and a later sync must not widen an unsuccessful snapshot.
    monkeypatch.setattr(store, 'get_encryptor', lambda: encryptor)
    storage._write_json(storage._chat_file(fork['id']), fork)
    from app.context import set_conversation_id
    set_conversation_id(fork['id'])
    with pytest.raises(store.RetainedResultError):
        store.read_page(receipt['handle'])


def test_key_unavailable_cleanup_retries_without_refreshing_expiry(isolated, monkeypatch):
    store, _ = api()
    from app.plugins import data_retention
    from types import SimpleNamespace
    root, encryptor = isolated
    now = store.time.time()
    monkeypatch.setattr(store.time, 'time', lambda: now)
    monkeypatch.setattr(data_retention, '_enforcer', SimpleNamespace(
        get_ttl_seconds=lambda category:60,
        is_expired=lambda created, category:store.time.time() > created + 60))
    receipt = store.retain('EXPIRED_ENCRYPTED', project_root=str(root),
                           conversation_id='acceptance-owner', tool_use_id='first', tool_name='probe')
    path = next(store._root().glob('*/' + receipt['handle'] + '.json'))
    ciphertext = path.read_bytes()
    monkeypatch.setattr(store.time, 'time', lambda:now + 61)
    def unavailable(payload):
        raise ValueError('key unavailable')
    with monkeypatch.context() as patch:
        patch.setattr(encryptor, 'decrypt', unavailable)
        store.cleanup()
        assert path.read_bytes() == ciphertext
        with pytest.raises(store.RetainedResultError):
            store.read_page(receipt['handle'])
    store.cleanup()
    assert not path.exists()


def test_cli_first_save_preserves_eager_identity_and_reader_ownership(isolated):
    store, _ = api()
    from app.cli import CLI, save_session, load_session
    from app.context import set_conversation_id
    root, _ = isolated
    cli = CLI()  # Actual constructor assigns stable id before the first turn.
    initial = cli.conversation_id
    set_conversation_id(initial)
    receipt = store.retain('BEFORE_FIRST_SAVE', project_root=str(root), conversation_id=initial,
                           tool_use_id='first', tool_name='probe')
    cli.history = [{'type':'ai', 'content':receipt['handle']}]
    sid = save_session(cli, cleanup=False)
    assert cli.conversation_id == initial == 'cli_' + sid
    resumed = CLI()
    saved = load_session(sid)
    resumed._session_id, resumed.history = saved['id'], saved['history']
    set_conversation_id(resumed.conversation_id)
    assert resumed.conversation_id == initial
    assert store.read_page(receipt['handle'])['text'] == 'BEFORE_FIRST_SAVE'
