"""Bead saves must not overwrite unrelated updates to their shared chat."""
import time
from contextlib import contextmanager

import pytest

from app.models.bead import Bead, BeadTree
from app.storage.beads import save_bead_tree
from app.storage.chats import ChatStorage
from app.utils import chat_message_ops


@pytest.fixture
def storage(tmp_path, monkeypatch):
    monkeypatch.setenv("ZIYA_HOME", str(tmp_path / "home"))
    storage = ChatStorage(tmp_path / "project")
    now = int(time.time() * 1000)
    for cid in ("root", "child"):
        record = {
            "id": cid, "title": cid, "messages": [],
            "createdAt": now, "lastActiveAt": now, "_version": now,
        }
        if cid == "child":
            record["lineageRootId"] = "root"
        storage._write_json(storage._chat_file(cid), record)
    return storage


@pytest.mark.parametrize("conversation_id", ["root", "child"])
def test_save_preserves_post_and_metadata_after_resolution(
    storage, monkeypatch, conversation_id,
):
    path = storage._chat_file("root")
    original_get = storage.get
    original_read = storage._read_json
    original_write = storage._write_json
    original_lock = chat_message_ops.chat_record_lock
    posted = {}
    locked = False
    locked_reads = []
    locked_writes = []

    def get_then_post(cid):
        snapshot = original_get(cid)
        if cid == "root" and not posted:
            with original_lock(storage):
                raw = original_read(path)
                raw["messages"].append({
                    "id": "report", "role": "peer", "content": "REPORT",
                    "timestamp": int(time.time() * 1000),
                })
                raw["title"] = "updated title"
                raw["hasUnreadResponse"] = True
                raw["_deletedMessages"] = {"ids": ["removed-message"]}
                raw["_version"] = int(time.time() * 1000) + 100_000
                posted.update(raw)
                original_write(path, raw)
        return snapshot

    @contextmanager
    def tracked_lock(s):
        nonlocal locked
        with original_lock(s):
            locked = True
            try:
                yield
            finally:
                locked = False

    def read(p):
        if locked:
            locked_reads.append(p)
        return original_read(p)

    def write(p, raw):
        if "_beads" in raw:
            assert locked, "Bead write must hold the message-record lock"
            locked_writes.append(p)
        original_write(p, raw)

    monkeypatch.setattr(storage, "get", get_then_post)
    monkeypatch.setattr(storage, "_read_json", read)
    monkeypatch.setattr(storage, "_write_json", write)
    monkeypatch.setattr(chat_message_ops, "chat_record_lock", tracked_lock)
    bead = Bead(content="new task", status="parked")
    save_bead_tree(BeadTree(beads=[bead]), storage, conversation_id)
    result = original_read(path)
    assert posted and path in locked_reads and locked_writes == [path]
    assert result["_beads"] == [bead.model_dump()]
    assert result["_version"] > posted["_version"]
    for key, value in posted.items():
        if key not in ("_beads", "_version"):
            assert result[key] == value, key
    assert "_beads" not in original_read(storage._chat_file("child"))
