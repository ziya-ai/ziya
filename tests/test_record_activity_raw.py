"""The 5-second run heartbeat neither builds the run model nor rewrites the chat.

Stall log of 2026-12-25 (332 full garbage collections in 1 h 47 min): the
heartbeat thread was caught in ``record_activity -> get() -> TaskRun(...)``
(4 samples) and in ``record_activity -> _touch_source_conversation ->
ChatStorage.touch`` (3 samples).  Every heartbeat validated the whole run
record (up to 7 MB) into a model and dumped it back, and every 30 s it read,
decrypted, parsed and rewrote the bound conversation's whole record (up to
24 MB) to move ``lastActiveAt``.

What must hold:
  * a heartbeat builds no TaskRun and still records what it records;
  * a heartbeat moves the conversation's recency at most once per
    ``HEARTBEAT_TOUCH_INTERVAL_S``; a status change still moves it at the
    shorter interval.
"""
import pytest

import app.storage.task_runs as tr
from app.models.chat import ChatCreate
from app.models.task_run import TaskRunCreate
from app.storage.chats import ChatStorage
from app.storage.task_runs import TaskRunStorage


@pytest.fixture
def setup(tmp_path, monkeypatch):
    tr._chat_touch_times.clear()
    chats = ChatStorage(tmp_path)
    chat = chats.create(ChatCreate(title="t"))
    runs = TaskRunStorage(tmp_path)
    run = runs.create(TaskRunCreate(card_id="c", source_conversation_id=chat.id))
    runs.update_status(run.id, "running")
    yield runs, run.id, chats, chat.id
    tr._chat_touch_times.clear()


def test_a_heartbeat_builds_no_run_model(setup, monkeypatch):
    runs, run_id, _c, _ = setup
    real = tr.TaskRun
    monkeypatch.setattr(tr, "TaskRun", lambda **kw: pytest.fail("built a TaskRun"))
    assert runs.record_activity(run_id, note="ran grep: x", source="model") is not None
    assert runs.record_activity(run_id, note=None, min_interval_s=0) is not None
    assert runs.record_activity(run_id, note="ran grep: x", min_interval_s=60) is None
    monkeypatch.setattr(tr, "TaskRun", real)
    got = runs.get(run_id)                                   # the record still validates
    assert got.progress_note == "ran grep: x" and got.last_activity_at
    assert [(n.note, n.source) for n in got.progress_notes] == [("ran grep: x", "model")]
    assert runs.control_flags(run_id) == (False, False)


def test_a_terminal_run_is_still_left_alone(setup, monkeypatch):
    runs, run_id, _c, _ = setup
    runs.update_status(run_id, "done")
    monkeypatch.setattr(tr, "TaskRun", lambda **kw: pytest.fail("built a TaskRun"))
    assert runs.record_activity(run_id, note="late") is None


def test_heartbeats_touch_the_conversation_rarely(setup, monkeypatch):
    runs, run_id, chats, chat_id = setup
    touched = []
    monkeypatch.setattr(ChatStorage, "touch", lambda self, cid: touched.append(cid))
    clock = [10_000.0]
    monkeypatch.setattr(tr.time, "time", lambda: clock[0])
    tr._chat_touch_times.clear()
    runs.record_activity(run_id, note="a")
    assert touched == [chat_id]                              # control: it does touch
    for i in range(9):                                       # 9 heartbeats, 31 s apart: 279 s
        clock[0] += 31
        runs.record_activity(run_id, note=f"n{i}")
    assert touched == [chat_id]
    clock[0] += tr.HEARTBEAT_TOUCH_INTERVAL_S
    runs.record_activity(run_id, note="later")
    assert touched == [chat_id, chat_id]
    clock[0] += tr.CHAT_TOUCH_INTERVAL_S + 1
    runs.update_status(run_id, "held")                       # a transition: short interval
    assert len(touched) == 3
