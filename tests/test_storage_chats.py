"""
Tests for app.storage.chats and app.storage.base — file-based chat storage.

Covers:
  - CRUD operations (create, read, update, delete)
  - list_summaries preserves _version
  - add_message appends and updates lastActiveAt
  - remove_context_from_all_chats / remove_skill_from_all_chats
  - Atomic write safety (tmp file cleanup on error)
  - Corrupt JSON handling (returns None, doesn't crash)
  - Group filtering in list()
"""

import json
import time
from pathlib import Path

import pytest

from app.models.chat import Chat, ChatCreate, ChatUpdate, Message
from app.storage.chats import ChatStorage


@pytest.fixture
def storage(tmp_path):
    """Create a ChatStorage backed by a temp directory."""
    project_dir = tmp_path / "test-project"
    project_dir.mkdir()
    return ChatStorage(project_dir)


@pytest.fixture
def sample_chat(storage) -> Chat:
    """Create a sample chat via the storage API."""
    data = ChatCreate(title="Test Chat")
    return storage.create(data)


# ── Branch lineage round-trip (bead-branching prerequisite) ──────────
# The three branchedFrom / branchedAtMessageIndex / branchedFromLabel
# fields are authored by the frontend at fork time and must survive the
# write→read round-trip the sync layer relies on (the same path bulk-sync
# uses: _write_json a dict, then storage.get reconstructs a Chat).
# See design/bead-branching.md.

def test_branch_lineage_fields_round_trip(storage, sample_chat):
    """Lineage fields survive a write→read round-trip via storage."""
    raw = storage._read_json(storage._chat_file(sample_chat.id))
    raw["branchedFrom"] = "parent-conv-123"
    raw["branchedAtMessageIndex"] = 7
    raw["branchedFromLabel"] = "investigate microburst drops"
    storage._write_json(storage._chat_file(sample_chat.id), raw)

    loaded = storage.get(sample_chat.id)
    assert loaded.branchedFrom == "parent-conv-123"
    assert loaded.branchedAtMessageIndex == 7
    assert loaded.branchedFromLabel == "investigate microburst drops"


def test_branch_lineage_absent_on_normal_chat(storage, sample_chat):
    """A conversation that was never branched has null lineage fields —
    the fields are opt-in and default to None on trunk conversations."""
    loaded = storage.get(sample_chat.id)
    assert loaded.branchedFrom is None
    assert loaded.branchedAtMessageIndex is None
    assert loaded.branchedFromLabel is None


# ── Create ─────────────────────────────────────────────────────────

class TestCreate:

    def test_create_returns_chat_with_id(self, storage):
        chat = storage.create(ChatCreate(title="My Chat"))
        assert chat.id
        assert chat.title == "My Chat"
        assert chat.messages == []
        assert chat.createdAt > 0
        assert chat.lastActiveAt > 0

    def test_create_with_group_id(self, storage):
        chat = storage.create(ChatCreate(title="Grouped", groupId="grp-1"))
        assert chat.groupId == "grp-1"

    def test_create_with_default_contexts(self, storage):
        chat = storage.create(
            ChatCreate(title="With Defaults"),
            default_context_ids=["ctx-1", "ctx-2"],
            default_skill_ids=["skill-1"],
        )
        assert chat.contextIds == ["ctx-1", "ctx-2"]
        assert chat.skillIds == ["skill-1"]

    def test_create_explicit_contexts_override_defaults(self, storage):
        chat = storage.create(
            ChatCreate(title="Explicit", contextIds=["my-ctx"]),
            default_context_ids=["default-ctx"],
        )
        assert chat.contextIds == ["my-ctx"]

    def test_create_persists_to_disk(self, storage):
        chat = storage.create(ChatCreate(title="Persisted"))
        # Verify the file exists
        chat_file = storage._chat_file(chat.id)
        assert chat_file.exists()
        data = json.loads(chat_file.read_text())
        assert data["title"] == "Persisted"


# ── Get ────────────────────────────────────────────────────────────

class TestGet:

    def test_get_existing(self, storage, sample_chat):
        retrieved = storage.get(sample_chat.id)
        assert retrieved is not None
        assert retrieved.id == sample_chat.id
        assert retrieved.title == sample_chat.title

    def test_get_nonexistent(self, storage):
        assert storage.get("nonexistent-id") is None


# ── List ───────────────────────────────────────────────────────────

class TestList:

    def test_list_all(self, storage):
        storage.create(ChatCreate(title="A"))
        storage.create(ChatCreate(title="B"))
        chats = storage.list()
        assert len(chats) == 2

    def test_list_sorted_by_last_active(self, storage):
        c1 = storage.create(ChatCreate(title="Older"))
        time.sleep(0.05)
        c2 = storage.create(ChatCreate(title="Newer"))
        chats = storage.list()
        # Newest first
        assert chats[0].id == c2.id

    def test_list_by_group(self, storage):
        storage.create(ChatCreate(title="Group A", groupId="grp-a"))
        storage.create(ChatCreate(title="Group B", groupId="grp-b"))
        storage.create(ChatCreate(title="No Group"))

        grp_a = storage.list(group_id="grp-a")
        assert len(grp_a) == 1
        assert grp_a[0].title == "Group A"

    def test_list_ungrouped(self, storage):
        storage.create(ChatCreate(title="Grouped", groupId="grp-a"))
        storage.create(ChatCreate(title="Ungrouped"))

        ungrouped = storage.list(group_id="ungrouped")
        assert len(ungrouped) == 1
        assert ungrouped[0].title == "Ungrouped"

    def test_list_empty_storage(self, storage):
        assert storage.list() == []

    def test_list_ignores_underscore_files(self, storage):
        """Files like _groups.json should not appear as chats."""
        (storage.chats_dir / "_groups.json").write_text('{"version": 1}')
        storage.create(ChatCreate(title="Real Chat"))
        chats = storage.list()
        assert len(chats) == 1


# ── List Summaries ─────────────────────────────────────────────────

class TestListSummaries:

    def test_summaries_have_no_messages(self, storage, sample_chat):
        # Add a message first
        msg = Message(id="m1", role="human", content="hello", timestamp=int(time.time() * 1000))
        storage.add_message(sample_chat.id, msg)

        summaries = storage.list_summaries()
        assert len(summaries) == 1
        assert summaries[0].messageCount == 1
        # ChatSummary should not have a messages field
        assert not hasattr(summaries[0], "messages") or summaries[0].model_dump().get("messages") is None

    def test_summaries_preserve_version(self, storage, tmp_path):
        """If a chat has _version in extra fields, it should appear in summary."""
        # Manually write a chat with _version
        chat_id = "versioned-chat"
        chat_data = {
            "id": chat_id,
            "title": "Versioned",
            "messages": [],
            "createdAt": int(time.time() * 1000),
            "lastActiveAt": int(time.time() * 1000),
            "_version": 1719900000000,
            "branchedFrom": "parent-chat",
            "branchedAtMessageIndex": 4,
            "branchedFromLabel": "follow the queued work",
        }
        (storage.chats_dir / f"{chat_id}.json").write_text(json.dumps(chat_data))

        summaries = storage.list_summaries()
        assert len(summaries) == 1
        # _version should be preserved via extra fields
        summary_dump = summaries[0].model_dump()
        assert summary_dump.get("_version") == 1719900000000
        assert summary_dump["branchedFrom"] == "parent-chat"
        assert summary_dump["branchedAtMessageIndex"] == 4
        assert summary_dump["branchedFromLabel"] == "follow the queued work"

    def _write_raw(self, storage, chat_id, **extra):
        data = {
            "id": chat_id, "title": "Flagged", "messages": [],
            "createdAt": int(time.time() * 1000),
            "lastActiveAt": int(time.time() * 1000),
            **extra,
        }
        (storage.chats_dir / f"{chat_id}.json").write_text(json.dumps(data))

    def test_summaries_carry_flags_and_flag_color(self, storage):
        # The sidebar renders flags from the SUMMARY listing, so an
        # undeclared field here is invisible to the UI even though the
        # full Chat record round-trips it via extra="allow".
        self._write_raw(storage, "flagged",
                        flags=["priority", "blocked"], flagColor="red")
        s = next(s for s in storage.list_summaries() if s.id == "flagged")
        assert s.flags == ["priority", "blocked"]
        assert s.flagColor == "red"

    def test_unflagged_chat_defaults_to_empty_not_absent(self, storage):
        # Consumers must never have to distinguish absent from empty.
        self._write_raw(storage, "plain")
        s = next(s for s in storage.list_summaries() if s.id == "plain")
        assert s.flags == []
        assert s.flagColor is None

    def test_malformed_flags_do_not_break_the_listing(self, storage):
        # A hand-edited or pre-feature record must not fail the whole
        # listing — one bad field would blank the entire sidebar.
        self._write_raw(storage, "bad", flags="priority")  # str, not list
        s = next(s for s in storage.list_summaries() if s.id == "bad")
        assert s.flags == []

    def test_flags_survive_the_summary_mtime_cache(self, storage):
        # list_summaries caches the BUILT summary per file; a second call
        # must return the same flags rather than a pre-cache shape.
        self._write_raw(storage, "cached", flags=["priority"], flagColor="blue")
        first = next(s for s in storage.list_summaries() if s.id == "cached")
        second = next(s for s in storage.list_summaries() if s.id == "cached")
        assert first.flags == second.flags == ["priority"]
        assert first.flagColor == second.flagColor == "blue"

    def test_cleared_flags_are_reported_as_cleared(self, storage):
        # Clearing is a real state, not an absence: an empty list and a null
        # color must be reported verbatim so the merge can propagate them.
        self._write_raw(storage, "cleared", flags=[], flagColor=None)
        s = next(s for s in storage.list_summaries() if s.id == "cleared")
        assert s.flags == []
        assert s.flagColor is None

    def test_summaries_carry_pinned(self, storage):
        # Same reason as flags: the sidebar builds its pinned set from the
        # SUMMARY listing, so a pin made in another browser is invisible
        # unless the summary declares the field.
        self._write_raw(storage, "pinned", pinned=True)
        self._write_raw(storage, "unpinned", pinned=False)
        self._write_raw(storage, "never")
        by_id = {s.id: s for s in storage.list_summaries()}
        assert by_id["pinned"].pinned is True
        assert by_id["unpinned"].pinned is False
        assert by_id["never"].pinned is False
        assert by_id["pinned"].model_dump()["pinned"] is True

    def test_malformed_pinned_is_not_a_pin(self, storage):
        # Only a real boolean true pins; a truthy string must not, and must
        # not fail the listing.
        self._write_raw(storage, "odd", pinned="yes")
        s = next(s for s in storage.list_summaries() if s.id == "odd")
        assert s.pinned is False

    def test_api_summary_carries_pinned(self):
        # The second summary builder (full Chat -> ChatSummary), used by the
        # single-chat and global-chat paths.  Chat carries the field as an
        # extra, so it has to be read from the dump.
        from app.api.chats import _chat_to_summary
        from app.models.chat import Chat
        now = int(time.time() * 1000)
        base = dict(id="c", title="t", messages=[], createdAt=now, lastActiveAt=now)
        assert _chat_to_summary(Chat(**base, pinned=True)).pinned is True
        assert _chat_to_summary(Chat(**base)).pinned is False


# ── Update ─────────────────────────────────────────────────────────

class TestUpdate:

    def test_update_title(self, storage, sample_chat):
        updated = storage.update(sample_chat.id, ChatUpdate(title="New Title"))
        assert updated is not None
        assert updated.title == "New Title"
        # Verify persisted
        reloaded = storage.get(sample_chat.id)
        assert reloaded.title == "New Title"

    def test_update_updates_last_active(self, storage, sample_chat):
        original_time = sample_chat.lastActiveAt
        time.sleep(0.05)
        updated = storage.update(sample_chat.id, ChatUpdate(title="Updated"))
        assert updated.lastActiveAt > original_time

    def test_update_nonexistent_returns_none(self, storage):
        result = storage.update("nonexistent", ChatUpdate(title="Nope"))
        assert result is None

    def test_update_partial_preserves_other_fields(self, storage):
        chat = storage.create(ChatCreate(title="Original", groupId="grp-1"))
        updated = storage.update(chat.id, ChatUpdate(title="Changed"))
        assert updated.groupId == "grp-1"


# ── Delete ─────────────────────────────────────────────────────────

class TestDelete:

    def test_delete_existing(self, storage, sample_chat):
        assert storage.delete(sample_chat.id)
        assert storage.get(sample_chat.id) is None

    def test_delete_nonexistent(self, storage):
        assert not storage.delete("nonexistent-id")

    def test_delete_removes_file(self, storage, sample_chat):
        chat_file = storage._chat_file(sample_chat.id)
        assert chat_file.exists()
        storage.delete(sample_chat.id)
        assert not chat_file.exists()


# ── Add Message ────────────────────────────────────────────────────

class TestAddMessage:

    def test_add_message(self, storage, sample_chat):
        msg = Message(id="m1", role="human", content="Hello!", timestamp=int(time.time() * 1000))
        result = storage.add_message(sample_chat.id, msg)
        assert result is not None
        assert len(result.messages) == 1
        assert result.messages[0].content == "Hello!"

    def test_add_multiple_messages(self, storage, sample_chat):
        for i in range(3):
            msg = Message(id=f"m{i}", role="human", content=f"msg {i}", timestamp=int(time.time() * 1000))
            storage.add_message(sample_chat.id, msg)
        chat = storage.get(sample_chat.id)
        assert len(chat.messages) == 3

    def test_add_message_updates_last_active(self, storage, sample_chat):
        original_time = sample_chat.lastActiveAt
        time.sleep(0.05)
        msg = Message(id="m1", role="human", content="Hi", timestamp=int(time.time() * 1000))
        result = storage.add_message(sample_chat.id, msg)
        assert result.lastActiveAt > original_time

    def test_add_message_to_nonexistent_returns_none(self, storage):
        msg = Message(id="m1", role="human", content="Hi", timestamp=int(time.time() * 1000))
        assert storage.add_message("nonexistent", msg) is None


# ── remove_context / remove_skill ──────────────────────────────────

class TestRemoveReferences:

    def test_remove_context_from_all(self, storage):
        c1 = storage.create(ChatCreate(title="A", contextIds=["ctx-1", "ctx-2"]))
        c2 = storage.create(ChatCreate(title="B", contextIds=["ctx-1"]))
        c3 = storage.create(ChatCreate(title="C", contextIds=["ctx-3"]))

        storage.remove_context_from_all_chats("ctx-1")

        assert "ctx-1" not in storage.get(c1.id).contextIds
        assert "ctx-2" in storage.get(c1.id).contextIds
        assert "ctx-1" not in storage.get(c2.id).contextIds
        assert "ctx-3" in storage.get(c3.id).contextIds

    def test_remove_skill_from_all(self, storage):
        c1 = storage.create(ChatCreate(title="A", skillIds=["s1", "s2"]))
        c2 = storage.create(ChatCreate(title="B", skillIds=["s1"]))

        storage.remove_skill_from_all_chats("s1")

        assert "s1" not in storage.get(c1.id).skillIds
        assert "s2" in storage.get(c1.id).skillIds
        assert "s1" not in storage.get(c2.id).skillIds


# ── Base storage edge cases ────────────────────────────────────────

class TestBaseStorageEdgeCases:

    def test_corrupt_json_returns_none(self, storage):
        """Corrupt JSON files should return None, not crash."""
        bad_file = storage.chats_dir / "corrupt.json"
        bad_file.write_text("{invalid json content!!!")
        result = storage._read_json(bad_file)
        assert result is None

    def test_missing_file_returns_none(self, storage):
        result = storage._read_json(storage.chats_dir / "nonexistent.json")
        assert result is None

    def test_atomic_write_creates_file(self, storage, tmp_path):
        target = tmp_path / "atomic_test.json"
        storage._write_json(target, {"key": "value"})
        assert target.exists()
        assert json.loads(target.read_text()) == {"key": "value"}

    def test_atomic_write_no_tmp_leftover(self, storage, tmp_path):
        """After a successful write, no .tmp file should remain."""
        target = tmp_path / "clean.json"
        storage._write_json(target, {"clean": True})
        assert not (tmp_path / "clean.tmp").exists()
