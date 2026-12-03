"""Ancillary retained-result cleanup cannot skip primary deletion housekeeping."""
from unittest.mock import Mock

import pytest


def test_chat_deletion_completes_when_sidecar_cleanup_fails(isolated, monkeypatch):
    from app.storage.chats import ChatStorage
    from app.models.chat import ChatCreate
    from app.utils import tool_result_store
    root, _ = isolated
    storage = ChatStorage(root.parent / 'home/projects/delete-failure')
    chat = storage.create(ChatCreate(title='delete'))
    cleanup = Mock(side_effect=OSError('unavailable'))
    bindings = Mock()
    monkeypatch.setattr(tool_result_store, 'delete_owner', cleanup)
    monkeypatch.setattr(storage, '_remove_orphaned_bindings', bindings)
    assert storage.delete(chat.id)
    assert not storage._chat_file(chat.id).exists()
    cleanup.assert_called_once_with(chat.id)
    bindings.assert_called_once_with(chat.id)


def test_run_deletion_finishes_lock_cleanup_on_sidecar_failure(isolated, monkeypatch):
    from app.storage.task_runs import TaskRunStorage
    from app.utils import tool_result_store
    root, _ = isolated
    storage = TaskRunStorage(root.parent / 'home/projects/run-delete-failure')
    storage._write_json(storage._run_file('run-one'), {'id': 'run-one'})
    lock = storage._lock_file('run-one')
    lock.touch()
    monkeypatch.setattr(tool_result_store, 'cleanup', Mock(side_effect=OSError('unavailable')))
    assert storage.delete('run-one')
    assert not storage._run_file('run-one').exists()
    assert not lock.exists()
