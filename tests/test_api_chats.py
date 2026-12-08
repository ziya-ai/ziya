"""
Tests for app.api.chats — Chat and group REST API endpoints.

Covers:
  - bulk-sync: creates, updates, skips based on _version
  - list chats with/without messages
  - Single chat CRUD
  - Chat group CRUD
  - Version conflict resolution
  - Timestamp repair endpoint
"""

import json
import os
import time
from pathlib import Path
from unittest.mock import patch

import pytest
from fastapi.testclient import TestClient

from app.models.chat import Chat, Message
from app.models.project import Project, ProjectSettings


@pytest.fixture
def ziya_home(tmp_path):
    """Set up a fake ZIYA_HOME with a project."""
    home = tmp_path / ".ziya"
    home.mkdir()
    return home


@pytest.fixture
def project_dir(ziya_home):
    """Create a project directory structure."""
    project_id = "test-project-001"
    proj_dir = ziya_home / "projects" / project_id
    proj_dir.mkdir(parents=True)
    (proj_dir / "chats").mkdir()

    # Write project.json
    project_data = {
        "id": project_id,
        "name": "Test Project",
        "path": "/some/test/path",
        "settings": {
            "defaultContextIds": [],
            "defaultSkillIds": [],
        },
        "createdAt": int(time.time() * 1000),
        "lastAccessedAt": int(time.time() * 1000),
    }
    (proj_dir / "project.json").write_text(json.dumps(project_data))
    return project_id


@pytest.fixture
def client(ziya_home, project_dir):
    """Create a FastAPI test client with mocked ZIYA_HOME."""
    # Patch paths before importing the router
    with patch.dict(os.environ, {"ZIYA_HOME": str(ziya_home)}):
        with patch("app.api.chats.get_ziya_home", return_value=ziya_home):
            with patch("app.api.chats.get_project_dir", return_value=ziya_home / "projects" / project_dir):
                from fastapi import FastAPI
                from app.api.chats import router

                app = FastAPI()
                app.include_router(router)
                yield TestClient(app), project_dir


def _make_chat(chat_id: str, title: str = "Test", version: int = None, messages=None) -> dict:
    """Helper to create a chat dict for bulk-sync."""
    now = int(time.time() * 1000)
    data = {
        "id": chat_id,
        "title": title,
        "messages": messages or [],
        "createdAt": now,
        "lastActiveAt": now,
    }
    if version is not None:
        data["_version"] = version
    return data


def _make_message(content: str = "hello", role: str = "human") -> dict:
    return {
        "id": f"msg-{time.time()}",
        "role": role,
        "content": content,
        "timestamp": int(time.time() * 1000),
    }


# ── Bulk Sync ──────────────────────────────────────────────────────

class TestBulkSync:

    def test_create_new_chats(self, client):
        tc, pid = client
        chats = [
            _make_chat("chat-1", "First"),
            _make_chat("chat-2", "Second"),
        ]
        resp = tc.post(f"/api/v1/projects/{pid}/chats/bulk-sync", json={"chats": chats})
        assert resp.status_code == 200
        result = resp.json()
        assert result["created"] == 2
        assert result["updated"] == 0
        assert result["skipped"] == 0

    def test_update_existing_chat_newer_version(self, client):
        tc, pid = client
        # First create
        chats = [_make_chat("chat-1", "Original", version=1000)]
        tc.post(f"/api/v1/projects/{pid}/chats/bulk-sync", json={"chats": chats})

        # Then update with newer version
        updated = [_make_chat("chat-1", "Updated", version=2000)]
        resp = tc.post(f"/api/v1/projects/{pid}/chats/bulk-sync", json={"chats": updated})
        result = resp.json()
        assert result["updated"] == 1
        assert result["created"] == 0

        # Verify the update was applied
        get_resp = tc.get(f"/api/v1/projects/{pid}/chats/chat-1")
        assert get_resp.json()["title"] == "Updated"

    def test_skip_older_version(self, client):
        tc, pid = client
        # Create with version 2000
        chats = [_make_chat("chat-1", "Newer", version=2000)]
        tc.post(f"/api/v1/projects/{pid}/chats/bulk-sync", json={"chats": chats})

        # Try to sync with older version
        old = [_make_chat("chat-1", "Older", version=1000)]
        resp = tc.post(f"/api/v1/projects/{pid}/chats/bulk-sync", json={"chats": old})
        result = resp.json()
        assert result["skipped"] == 1

        # Verify original is preserved
        get_resp = tc.get(f"/api/v1/projects/{pid}/chats/chat-1")
        assert get_resp.json()["title"] == "Newer"

    def test_mixed_create_update_skip(self, client):
        tc, pid = client
        # Pre-populate one chat
        tc.post(f"/api/v1/projects/{pid}/chats/bulk-sync",
                json={"chats": [_make_chat("existing", "Old", version=1000)]})

        # Sync: 1 new, 1 update (newer), 1 skip (older)
        chats = [
            _make_chat("brand-new", "New Chat"),
            _make_chat("existing", "Updated", version=2000),
        ]
        resp = tc.post(f"/api/v1/projects/{pid}/chats/bulk-sync", json={"chats": chats})
        result = resp.json()
        assert result["created"] == 1
        assert result["updated"] == 1

    def test_empty_bulk_sync(self, client):
        tc, pid = client
        resp = tc.post(f"/api/v1/projects/{pid}/chats/bulk-sync", json={"chats": []})
        result = resp.json()
        assert result["created"] == 0
        assert result["updated"] == 0

    def test_message_regression_blocked(self, client):
        """Syncing with fewer messages but newer version must preserve existing messages."""
        tc, pid = client
        full_messages = [_make_message(f"msg-{i}") for i in range(20)]
        chats = [_make_chat("chat-regress", "Full History", version=1000, messages=full_messages)]
        tc.post(f"/api/v1/projects/{pid}/chats/bulk-sync", json={"chats": chats})

        # Verify all 20 messages are stored
        resp = tc.get(f"/api/v1/projects/{pid}/chats/chat-regress")
        assert len(resp.json()["messages"]) == 20

        # Now sync with newer version but fewer messages (simulates shell leak)
        partial_messages = [full_messages[0], full_messages[-1]]  # first + last only
        partial = [_make_chat("chat-regress", "Full History", version=2000, messages=partial_messages)]
        resp = tc.post(f"/api/v1/projects/{pid}/chats/bulk-sync", json={"chats": partial})
        result = resp.json()
        assert result["updated"] == 1  # metadata updated

        # Messages must NOT have regressed
        resp = tc.get(f"/api/v1/projects/{pid}/chats/chat-regress")
        assert len(resp.json()["messages"]) == 20

    def test_message_regression_blocked_even_for_tiny_conversations(self, client):
        """Message-count shrinkage is blocked for ANY existing count >= 1.

        The old ``> 2`` threshold that let small conversations be freely
        replaced was removed deliberately (see chats.py): it was a hole that
        let blanked 2-message shells overwrite already-damaged records,
        compounding history loss.  Legitimate deletion must go through the
        explicit delete endpoint, not bulk-sync.  So a 2 -> 1 replacement is
        accepted as an update but the on-disk messages are preserved.
        """
        tc, pid = client
        chats = [_make_chat("chat-tiny", "Tiny", version=1000, messages=[_make_message("a"), _make_message("b")])]
        tc.post(f"/api/v1/projects/{pid}/chats/bulk-sync", json={"chats": chats})

        replacement = [_make_chat("chat-tiny", "Tiny", version=2000, messages=[_make_message("only one")])]
        resp = tc.post(f"/api/v1/projects/{pid}/chats/bulk-sync", json={"chats": replacement})
        assert resp.json()["updated"] == 1

        resp = tc.get(f"/api/v1/projects/{pid}/chats/chat-tiny")
        # Regression blocked: the two original messages are preserved.  Since
        # bulk-sync merges by id (app/utils/chat_message_ops.py), the pushed
        # message it has never seen is ADDED rather than discarded with the
        # rest of the payload; removal only happens via the message endpoints.
        contents = [m["content"] for m in resp.json()["messages"]]
        assert contents == ["a", "b", "only one"]

    def test_explicit_null_folder_clears_group(self, client):
        """Move-to-root regression: an explicit folderId/groupId null must WIN.

        The preserve-groupId guard restored existing.groupId whenever the
        merged groupId was None — but after parsing, an explicit null was
        indistinguishable from an absent field, so every move-to-root was
        reverted on the very push meant to persist it (and read-back
        snapped the chat into its old folder; if that folder was global,
        the chat re-inherited global visibility).
        """
        tc, pid = client
        chat = _make_chat("chat-reroot", "Rooted", version=1000)
        chat["groupId"] = "grp-global"
        tc.post(f"/api/v1/projects/{pid}/chats/bulk-sync", json={"chats": [chat]})

        moved = _make_chat("chat-reroot", "Rooted", version=2000)
        moved["folderId"] = None
        moved["groupId"] = None
        resp = tc.post(f"/api/v1/projects/{pid}/chats/bulk-sync", json={"chats": [moved]})
        assert resp.json()["updated"] == 1

        on_disk = tc.get(f"/api/v1/projects/{pid}/chats/chat-reroot").json()
        assert on_disk.get("groupId") is None
        assert on_disk.get("folderId") is None

    def test_omitted_folder_preserves_group(self, client):
        """The guard's documented purpose: a payload that says nothing
        about folder membership must not clear the existing groupId."""
        tc, pid = client
        chat = _make_chat("chat-keepgrp", "Grouped", version=1000)
        chat["groupId"] = "grp-keep"
        tc.post(f"/api/v1/projects/{pid}/chats/bulk-sync", json={"chats": [chat]})

        update = _make_chat("chat-keepgrp", "Renamed", version=2000)
        assert "groupId" not in update and "folderId" not in update
        resp = tc.post(f"/api/v1/projects/{pid}/chats/bulk-sync", json={"chats": [update]})
        assert resp.json()["updated"] == 1

        on_disk = tc.get(f"/api/v1/projects/{pid}/chats/chat-keepgrp").json()
        assert on_disk.get("groupId") == "grp-keep"


# ── List Chats ─────────────────────────────────────────────────────

class TestListChats:

    def test_list_without_messages(self, client):
        tc, pid = client
        # Create chats
        tc.post(f"/api/v1/projects/{pid}/chats/bulk-sync",
                json={"chats": [_make_chat("c1", "Chat 1", messages=[_make_message()])]})

        resp = tc.get(f"/api/v1/projects/{pid}/chats?include_messages=false")
        assert resp.status_code == 200
        items = resp.json()
        assert len(items) == 1
        assert items[0]["messageCount"] == 1
        # Summaries should NOT have full messages list
        assert "messages" not in items[0] or items[0].get("messages") is None

    def test_list_with_messages(self, client):
        tc, pid = client
        tc.post(f"/api/v1/projects/{pid}/chats/bulk-sync",
                json={"chats": [_make_chat("c1", "Chat 1", messages=[_make_message()])]})

        resp = tc.get(f"/api/v1/projects/{pid}/chats?include_messages=true")
        assert resp.status_code == 200
        items = resp.json()
        assert len(items) == 1
        assert len(items[0]["messages"]) == 1

    def test_the_summary_listing_carries_the_research_preference_and_its_clear(self, client):
        # 2026-12-07: a mode turned off in one browser came back from another,
        # because the listing other browsers sync from did not carry it.
        tc, pid = client
        chat = _make_chat("c1", "Chat", version=1000, messages=[_make_message()])
        chat["researchPreference"] = {"rigor": "quick"}
        tc.post(f"/api/v1/projects/{pid}/chats/bulk-sync", json={"chats": [chat]})
        url = f"/api/v1/projects/{pid}/chats?include_messages=false"
        assert tc.get(url).json()[0]["researchPreference"] == {"rigor": "quick"}
        chat["researchPreference"], chat["_version"] = None, 2000
        tc.post(f"/api/v1/projects/{pid}/chats/bulk-sync", json={"chats": [chat]})
        row = tc.get(url).json()[0]
        # Present and null: an absent field would leave a stale local value.
        assert "researchPreference" in row and row["researchPreference"] is None

    @pytest.mark.parametrize("include_messages", ["false", "true"])
    def test_the_listing_is_not_encoded_on_the_event_loop(self, client, monkeypatch, include_messages):
        # Stall report 2026-12-06: the loop sat in fastapi's jsonable_encoder
        # walking ~1,900 summaries the handler had returned as objects.  A
        # Response is passed through; anything else is encoded on the loop.
        import fastapi.routing as routing
        from fastapi.encoders import jsonable_encoder
        tc, pid = client
        chat = _make_chat("c1", "Chat 1", messages=[_make_message()])
        chat["researchPreference"] = {"rigor": "deep"}       # an undeclared (extra) field
        tc.post(f"/api/v1/projects/{pid}/chats/bulk-sync", json={"chats": [chat]})
        url = f"/api/v1/projects/{pid}/chats?include_messages={include_messages}"
        before = tc.get(url).json()

        encoded = []
        monkeypatch.setattr(routing, "jsonable_encoder",
                            lambda value, *a, **k: (encoded.append(value), jsonable_encoder(value, *a, **k))[1])
        # Control: a route that returns a plain dict does go through the encoder.
        assert tc.get("/api/v1/retention-policy").status_code == 200
        assert len(encoded) == 1

        resp = tc.get(url)
        assert resp.status_code == 200
        assert resp.headers["content-type"] == "application/json"
        assert len(encoded) == 1                             # the listing added none
        items = resp.json()
        assert items == before and items[0]["id"] == "c1"
        if include_messages == "true":
            # Extra fields ride on the full record; a summary is built field by field.
            assert items[0]["researchPreference"] == {"rigor": "deep"}

    def test_bulk_get_is_not_encoded_on_the_event_loop(self, client, monkeypatch):
        # Full message bodies for up to 200 chats per call: the heaviest of
        # the responses that were encoded on the loop.
        import fastapi.routing as routing
        from fastapi.encoders import jsonable_encoder
        tc, pid = client
        chat = _make_chat("c1", "Chat 1", messages=[_make_message("héllo")])
        chat["researchPreference"] = {"rigor": "deep"}
        tc.post(f"/api/v1/projects/{pid}/chats/bulk-sync", json={"chats": [chat]})
        url = f"/api/v1/projects/{pid}/chats/bulk-get"
        before = tc.post(url, json={"ids": ["c1", "nope"]}).json()

        encoded = []
        monkeypatch.setattr(routing, "jsonable_encoder",
                            lambda value, *a, **k: (encoded.append(value), jsonable_encoder(value, *a, **k))[1])
        assert tc.get("/api/v1/retention-policy").status_code == 200   # control
        assert len(encoded) == 1

        resp = tc.post(url, json={"ids": ["c1", "nope"]})
        assert resp.status_code == 200
        assert resp.headers["content-type"] == "application/json"
        assert len(encoded) == 1
        body = resp.json()
        assert body == before and body["missing"] == ["nope"]
        assert [c["id"] for c in body["chats"]] == ["c1"]
        assert body["chats"][0]["messages"][0]["content"] == "héllo"
        assert body["chats"][0]["researchPreference"] == {"rigor": "deep"}


# ── Single Chat CRUD ───────────────────────────────────────────────

class TestSingleChatCRUD:

    def test_get_chat(self, client):
        tc, pid = client
        tc.post(f"/api/v1/projects/{pid}/chats/bulk-sync",
                json={"chats": [_make_chat("c1", "My Chat")]})

        resp = tc.get(f"/api/v1/projects/{pid}/chats/c1")
        assert resp.status_code == 200
        assert resp.json()["title"] == "My Chat"

    def test_get_chat_does_not_mutate_timestamps(self, client):
        """Reading a chat via GET must not bump lastActiveAt.

        This is critical: the sync loop full-fetches conversations via this
        endpoint, and a side-effecting read would make old conversations
        appear recently active, corrupting sort order.
        """
        tc, pid = client
        tc.post(f"/api/v1/projects/{pid}/chats/bulk-sync",
                json={"chats": [_make_chat("c1", "Stable Chat", version=1000)]})
        original = tc.get(f"/api/v1/projects/{pid}/chats/c1").json()["lastActiveAt"]
        time.sleep(0.05)
        after_read = tc.get(f"/api/v1/projects/{pid}/chats/c1").json()["lastActiveAt"]
        assert after_read == original, "GET must not update lastActiveAt"

    def test_get_nonexistent_chat_404(self, client):
        tc, pid = client
        resp = tc.get(f"/api/v1/projects/{pid}/chats/nonexistent")
        assert resp.status_code == 404

    def test_delete_chat(self, client):
        tc, pid = client
        tc.post(f"/api/v1/projects/{pid}/chats/bulk-sync",
                json={"chats": [_make_chat("c1", "Doomed")]})

        resp = tc.delete(f"/api/v1/projects/{pid}/chats/c1")
        assert resp.status_code == 200

        resp = tc.get(f"/api/v1/projects/{pid}/chats/c1")
        assert resp.status_code == 404

    def test_delete_nonexistent_404(self, client):
        tc, pid = client
        resp = tc.delete(f"/api/v1/projects/{pid}/chats/nonexistent")
        assert resp.status_code == 404

    def test_add_message_to_chat(self, client):
        tc, pid = client
        tc.post(f"/api/v1/projects/{pid}/chats/bulk-sync",
                json={"chats": [_make_chat("c1", "Chat")]})

        msg = _make_message("Hello from test")
        resp = tc.post(f"/api/v1/projects/{pid}/chats/c1/messages", json=msg)
        assert resp.status_code == 200
        assert len(resp.json()["messages"]) == 1

    def test_add_message_to_nonexistent_404(self, client):
        tc, pid = client
        msg = _make_message("orphan message")
        resp = tc.post(f"/api/v1/projects/{pid}/chats/nonexistent/messages", json=msg)
        assert resp.status_code == 404


# ── Chat Groups ────────────────────────────────────────────────────

class TestChatGroups:

    def test_create_and_list_groups(self, client):
        tc, pid = client
        resp = tc.post(f"/api/v1/projects/{pid}/chat-groups",
                       json={"name": "My Group"})
        assert resp.status_code == 200
        group = resp.json()
        assert group["name"] == "My Group"

        list_resp = tc.get(f"/api/v1/projects/{pid}/chat-groups")
        assert len(list_resp.json()) == 1

    def test_delete_group_ungroups_chats(self, client):
        tc, pid = client
        # Create group
        grp_resp = tc.post(f"/api/v1/projects/{pid}/chat-groups",
                          json={"name": "Temp Group"})
        group_id = grp_resp.json()["id"]

        # Create a chat in that group
        tc.post(f"/api/v1/projects/{pid}/chats/bulk-sync",
                json={"chats": [_make_chat("c1", "Grouped Chat")]})
        tc.put(f"/api/v1/projects/{pid}/chats/c1",
               json={"groupId": group_id})

        # Delete the group
        del_resp = tc.delete(f"/api/v1/projects/{pid}/chat-groups/{group_id}")
        assert del_resp.status_code == 200

        # Chat should now be ungrouped (groupId == null)
        chat = tc.get(f"/api/v1/projects/{pid}/chats/c1").json()
        assert chat["groupId"] is None


# ── Timestamp Repair ───────────────────────────────────────────────

class TestTimestampRepair:

    def _write_inflated_chat(self, client, chat_id, title, msg_time, inflated_time):
        """Write a chat with timestamps inflated beyond the last message."""
        tc, pid = client
        chat = {
            "id": chat_id,
            "title": title,
            "messages": [{"id": "m1", "role": "human", "content": "hi", "timestamp": msg_time}],
            "createdAt": msg_time,
            "lastActiveAt": inflated_time,
            "lastAccessedAt": inflated_time,
            "_version": inflated_time,
        }
        tc.post(f"/api/v1/projects/{pid}/chats/bulk-sync", json={"chats": [chat]})

    def test_dry_run_does_not_modify(self, client):
        tc, pid = client
        msg_time = 1700000000000
        inflated = msg_time + 10 * 3600 * 1000  # 10 hours later
        self._write_inflated_chat(client, "inflated-1", "Old Chat", msg_time, inflated)

        resp = tc.post(f"/api/v1/projects/{pid}/chats/repair-timestamps?dry_run=true")
        result = resp.json()
        assert result["repaired"] == 1
        assert result["dry_run"] is True

        # Verify the chat was NOT modified
        chat = tc.get(f"/api/v1/projects/{pid}/chats/inflated-1").json()
        assert chat["lastActiveAt"] == inflated

    def test_apply_repairs_timestamps(self, client):
        tc, pid = client
        msg_time = 1700000000000
        inflated = msg_time + 10 * 3600 * 1000  # 10 hours later
        self._write_inflated_chat(client, "inflated-2", "Old Chat", msg_time, inflated)

        resp = tc.post(f"/api/v1/projects/{pid}/chats/repair-timestamps?dry_run=false")
        result = resp.json()
        assert result["repaired"] == 1
        assert result["dry_run"] is False
        assert result["repairs"][0]["fields"] == ["lastActiveAt", "lastAccessedAt", "_version"]

        # Verify the chat WAS repaired
        chat = tc.get(f"/api/v1/projects/{pid}/chats/inflated-2").json()
        assert chat["lastActiveAt"] == msg_time

    def test_no_repair_needed(self, client):
        """Chats whose timestamps match their last message are untouched."""
        tc, pid = client
        tc.post(f"/api/v1/projects/{pid}/chats/bulk-sync",
                json={"chats": [_make_chat("healthy", "Good Chat", messages=[_make_message()])]})

        resp = tc.post(f"/api/v1/projects/{pid}/chats/repair-timestamps?dry_run=true")
        result = resp.json()
        assert result["repaired"] == 0

    def test_idempotent(self, client):
        """Running repair twice produces zero changes on the second run."""
        tc, pid = client
        msg_time = 1700000000000
        inflated = msg_time + 10 * 3600 * 1000
        self._write_inflated_chat(client, "idem-1", "Old Chat", msg_time, inflated)

        # First repair
        tc.post(f"/api/v1/projects/{pid}/chats/repair-timestamps?dry_run=false")

        # Second repair — should find nothing
        resp = tc.post(f"/api/v1/projects/{pid}/chats/repair-timestamps?dry_run=true")
        assert resp.json()["repaired"] == 0

    def test_only_inflated_fields_repaired(self, client):
        """If only _version is inflated, only that field is repaired."""
        tc, pid = client
        msg_time = 1700000000000
        inflated = msg_time + 10 * 3600 * 1000
        chat = {
            "id": "partial-inflate",
            "title": "Partial",
            "messages": [{"id": "m1", "role": "human", "content": "hi", "timestamp": msg_time}],
            "createdAt": msg_time,
            "lastActiveAt": msg_time,       # OK
            "lastAccessedAt": msg_time,     # OK
            "_version": inflated,            # Inflated
        }
        tc.post(f"/api/v1/projects/{pid}/chats/bulk-sync", json={"chats": [chat]})

        resp = tc.post(f"/api/v1/projects/{pid}/chats/repair-timestamps?dry_run=false")
        result = resp.json()
        assert result["repaired"] == 1
        assert result["repairs"][0]["fields"] == ["_version"]

    def test_empty_conversations_skipped(self, client):
        """Chats with no messages are not flagged for repair."""
        tc, pid = client
        chat = _make_chat("empty", "Empty")
        chat["lastActiveAt"] = 9999999999999  # Absurdly high but no messages
        tc.post(f"/api/v1/projects/{pid}/chats/bulk-sync", json={"chats": [chat]})

        resp = tc.post(f"/api/v1/projects/{pid}/chats/repair-timestamps?dry_run=true")
        assert resp.json()["repaired"] == 0


# ── Error handling ─────────────────────────────────────────────────

class TestErrorHandling:

    def test_nonexistent_project_404(self, ziya_home):
        """Accessing a non-existent project should return 404."""
        with patch.dict(os.environ, {"ZIYA_HOME": str(ziya_home)}):
            with patch("app.api.chats.get_ziya_home", return_value=ziya_home):
                from fastapi import FastAPI
                from app.api.chats import router

                app = FastAPI()
                app.include_router(router)
                tc = TestClient(app)

                resp = tc.get("/api/v1/projects/nonexistent/chats")
                assert resp.status_code == 404
