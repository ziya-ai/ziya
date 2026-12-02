"""Files a conversation writes are auto-added to its context, or tracked.

THE DEFECT THIS EXISTS FOR
--------------------------
2026-09-24: this conversation's diff to pyproject.toml was applied twice and
the conversation never learned the file existed -- no change markers, and the
model reported the (already fixed) file as broken.  Neither write path told the
conversation anything: the apply button's request carries no conversation_id,
and the ``file_write`` tool never touches the chat record.

Phase 1 of design/auto-context-tiers.md:
  * a successful write of a file under ``auto_add_token_limit`` adds it to the
    chat's ``additionalFiles`` with owner ``auto`` (``_autoAddedFiles``), so it
    reaches the next prompt through the existing model-pinned merge;
  * a larger file is NOT added; it is recorded in ``_autoTrackedFiles`` (hashes,
    no content) and the model is told each turn that it exists and whether it
    changed on disk since this conversation last wrote it;
  * user-pinned files keep their owner; scratch paths (.ziya/, /tmp) are
    ignored; ``context_remove_file`` may remove ``auto`` files.

Every test drives a real entry point and asserts on the chat record or the
assembled prompt, not on an intermediate this file built.
"""
import asyncio
import json
import os
import time
from pathlib import Path

import pytest

from tests.test_context_management_tools import chat_env, _read_chat  # noqa: F401  (fixture)


def run(coro):
    return asyncio.get_event_loop().run_until_complete(coro)


@pytest.fixture
def writable(monkeypatch):
    """Let file_write write anywhere in the temp project (policy is not under test)."""
    monkeypatch.setattr("app.mcp.tools.fileio._check_write_allowed",
                        lambda *a, **kw: None)


@pytest.fixture
def small_limit(monkeypatch):
    """Make the size tier boundary tiny so 'large' is cheap to produce."""
    monkeypatch.setattr("app.utils.chat_context_files.resolve_auto_add_token_limit",
                        lambda *a, **kw: 20)


def _file_write(**kw):
    from app.mcp.tools.fileio import FileWriteTool
    return run(FileWriteTool().execute(**kw))


def _auto(chat):
    return chat.get("_autoAddedFiles") or []


def _tracked(chat):
    return chat.get("_autoTrackedFiles") or {}


# -- file_write ------------------------------------------------------------

class TestFileWrite:
    def test_small_write_is_auto_added(self, chat_env, writable):
        r = _file_write(path="notes.md", content="# notes\n")
        assert r.get("success"), r
        chat = _read_chat(chat_env)
        assert "notes.md" in chat["additionalFiles"]
        assert "notes.md" in _auto(chat)
        assert "notes.md" not in _tracked(chat)
        # the tool result tells the frontend what happened
        assert r.get("auto_context", {}).get("tier") == "included"

    def test_auto_added_file_reaches_the_prompt_merge(self, chat_env, writable):
        from app.utils.chat_context_files import get_model_pinned_files
        _file_write(path="notes.md", content="# notes\n")
        assert "notes.md" in get_model_pinned_files(chat_env["chat_id"])

    def test_large_write_is_tracked_not_added(self, chat_env, writable, small_limit):
        r = _file_write(path="big.md", content="word " * 400)
        assert r.get("success"), r
        chat = _read_chat(chat_env)
        assert "big.md" not in chat["additionalFiles"]
        assert "big.md" not in _auto(chat)
        entry = _tracked(chat)["big.md"]
        assert entry["tokens"] > 20
        assert entry["source"] == "file_write"
        assert entry["written_hash"] and entry["baseline_hash"] is None  # new file
        assert r.get("auto_context", {}).get("tier") == "tracked"

    def test_patch_mode_write_counts(self, chat_env, writable):
        r = _file_write(path="README.md", patch="# Hello", content="# Hi")
        assert r.get("success"), r
        chat = _read_chat(chat_env)
        assert "README.md" in _auto(chat)

    def test_existing_file_baseline_is_the_pre_write_content(self, chat_env, writable, small_limit):
        import hashlib
        p = Path(chat_env["project_root"]) / "big.md"
        p.write_text("old " * 400)
        before = hashlib.sha256(p.read_bytes()).hexdigest()
        _file_write(path="big.md", content="new " * 400)
        entry = _tracked(_read_chat(chat_env))["big.md"]
        assert entry["baseline_hash"] == before
        assert entry["written_hash"] == hashlib.sha256(p.read_bytes()).hexdigest()

    def test_user_pinned_file_keeps_user_ownership(self, chat_env, writable):
        p = Path(chat_env["project_root"]) / "existing" / "user-pinned.txt"
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text("x\n")
        _file_write(path="existing/user-pinned.txt", content="y\n")
        chat = _read_chat(chat_env)
        assert chat["additionalFiles"].count("existing/user-pinned.txt") == 1
        assert "existing/user-pinned.txt" not in _auto(chat)

    def test_scratch_write_is_ignored(self, chat_env, writable):
        r = _file_write(path=".ziya/scratch.md", content="x\n")
        assert r.get("success"), r
        chat = _read_chat(chat_env)
        assert not any(".ziya" in f for f in chat["additionalFiles"])
        assert not _tracked(chat)

    def test_growing_past_the_limit_does_not_duplicate(self, chat_env, writable, monkeypatch):
        """Included first, then rewritten large: stays included (phase 1 has
        no demotion), and is not also tracked."""
        _file_write(path="grow.md", content="small\n")
        monkeypatch.setattr("app.utils.chat_context_files.resolve_auto_add_token_limit",
                            lambda *a, **kw: 20)
        _file_write(path="grow.md", content="word " * 400)
        chat = _read_chat(chat_env)
        assert chat["additionalFiles"].count("grow.md") == 1
        assert "grow.md" not in _tracked(chat)

    def test_tracked_file_that_shrinks_is_promoted(self, chat_env, writable, monkeypatch):
        monkeypatch.setattr("app.utils.chat_context_files.resolve_auto_add_token_limit",
                            lambda *a, **kw: 20)
        _file_write(path="shrink.md", content="word " * 400)
        _file_write(path="shrink.md", content="tiny\n")
        chat = _read_chat(chat_env)
        assert "shrink.md" in _auto(chat)
        assert "shrink.md" not in _tracked(chat)


# -- the per-turn notice for tracked files ---------------------------------

class TestTrackedNotice:
    def test_notice_reports_unchanged_then_changed(self, chat_env, writable, small_limit):
        from app.utils.auto_context import format_tracked_files_notice
        _file_write(path="big.md", content="word " * 400)
        n1 = format_tracked_files_notice(chat_env["chat_id"], chat_env["project_root"])
        assert "big.md" in n1 and "unchanged since" in n1
        (Path(chat_env["project_root"]) / "big.md").write_text("edited " * 400)
        n2 = format_tracked_files_notice(chat_env["chat_id"], chat_env["project_root"])
        assert "big.md" in n2 and "CHANGED on disk" in n2
        # content is never included, only its existence and state
        assert "edited" not in n2 and "word word" not in n1

    def test_notice_reports_deleted_file(self, chat_env, writable, small_limit):
        from app.utils.auto_context import format_tracked_files_notice
        _file_write(path="big.md", content="word " * 400)
        (Path(chat_env["project_root"]) / "big.md").unlink()
        n = format_tracked_files_notice(chat_env["chat_id"], chat_env["project_root"])
        assert "big.md" in n and "no longer exists" in n

    def test_notice_empty_when_nothing_tracked(self, chat_env):
        from app.utils.auto_context import format_tracked_files_notice
        assert format_tracked_files_notice(chat_env["chat_id"], chat_env["project_root"]) == ""

    def test_notice_reaches_the_assembled_prompt(self, chat_env, writable, small_limit):
        """End to end: the notice is in what build_messages_for_streaming sends."""
        from app.server import build_messages_for_streaming
        _file_write(path="big.md", content="word " * 400)
        msgs = build_messages_for_streaming("hi", [], [], chat_env["chat_id"])
        blob = json.dumps(msgs, default=str)
        assert "big.md" in blob and "tracked" in blob.lower()


# -- apply-changes route ---------------------------------------------------

class _Req:
    def __init__(self, body):
        self._body = body

    async def json(self):
        return self._body


def _apply(env, conversation_id):
    # A .txt target keeps the pipeline's language validation out of the way;
    # the fixture's src/main.py ("line1\nline2\nline3") is not valid Python.
    from app.routes.diff_routes import apply_changes
    (Path(env["project_root"]) / "src" / "data.txt").write_text("line1\nline2\nline3\n")
    diff = ("diff --git a/src/data.txt b/src/data.txt\n--- a/src/data.txt\n+++ b/src/data.txt\n"
            "@@ -1,3 +1,3 @@\n line1\n-line2\n+line2 changed\n line3\n")
    body = {"diff": diff, "filePath": "src/data.txt", "requestId": "t1",
            "projectRoot": env["project_root"]}
    if conversation_id:
        body["conversation_id"] = conversation_id
    resp = run(apply_changes(_Req(body)))
    return resp, json.loads(resp.body)


class TestApplyRoute:
    def test_apply_with_conversation_id_auto_adds(self, chat_env):
        resp, data = _apply(chat_env, chat_env["chat_id"])
        assert resp.status_code == 200, data
        assert "line2 changed" in (Path(chat_env["project_root"]) / "src/data.txt").read_text()
        chat = _read_chat(chat_env)
        assert "src/data.txt" in chat["additionalFiles"]
        assert "src/data.txt" in _auto(chat)
        assert data.get("auto_context", {}).get("tier") == "included"

    def test_apply_without_conversation_id_changes_nothing(self, chat_env):
        resp, data = _apply(chat_env, None)
        assert resp.status_code == 200, data
        assert "line2 changed" in (Path(chat_env["project_root"]) / "src/data.txt").read_text()
        chat = _read_chat(chat_env)
        assert "src/data.txt" not in chat["additionalFiles"]


# -- context tools know about the auto owner -------------------------------

class TestContextTools:
    def test_remove_file_can_remove_an_auto_file(self, chat_env, writable):
        from app.mcp.tools.context_management import ContextRemoveFileTool
        _file_write(path="notes.md", content="# notes\n")
        r = run(ContextRemoveFileTool().execute(path="notes.md"))
        assert r.get("success"), r
        chat = _read_chat(chat_env)
        assert "notes.md" not in chat["additionalFiles"]
        assert "notes.md" not in _auto(chat)

    def test_remove_file_removes_user_pinned_too(self, chat_env):
        # Any owner is removable (tests/test_context_selection_tools.py).
        from app.mcp.tools.context_management import ContextRemoveFileTool
        r = run(ContextRemoveFileTool().execute(path="existing/user-pinned.txt"))
        assert r.get("success") is True and r["owner"] == "user"
        assert "existing/user-pinned.txt" not in _read_chat(chat_env)["additionalFiles"]

    def test_list_files_reports_auto_owner_and_tracked(self, chat_env, writable, monkeypatch):
        from app.mcp.tools.context_management import ContextListFilesTool
        _file_write(path="notes.md", content="# notes\n")
        monkeypatch.setattr("app.utils.chat_context_files.resolve_auto_add_token_limit",
                            lambda *a, **kw: 20)
        _file_write(path="big.md", content="word " * 400)
        r = run(ContextListFilesTool().execute())
        owners = {f["path"]: f["owner"] for f in r["files"]}
        assert owners["notes.md"] == "auto"
        assert owners["existing/user-pinned.txt"] == "user"
        assert [t["path"] for t in r.get("tracked", [])] == ["big.md"]


# -- clearing the automatic files, and the aggregate budget -----------------
#
# 2026-11-20: files added because the conversation wrote them were not
# cleared by the Files panel's "Remove N auto-added" button (it knew only the
# browser tab's own list), and nothing bounded how many accumulated.  With
# children spawned from such a conversation, each starting from a copy, the
# prompts grew until no turn fit.

class TestClearAutoAdded:
    def test_clear_removes_auto_files_and_keeps_the_rest(self, chat_env, writable):
        from app.mcp.tools.context_management import ContextAddFileTool
        from app.utils.auto_context import clear_auto_added, list_auto_added
        _file_write(path="notes.md", content="# notes\n")
        _file_write(path="more.md", content="# more\n")
        assert run(ContextAddFileTool().execute(path="README.md")).get("success")
        before = _read_chat(chat_env)
        # Control: all three kinds are in context before the clear.
        assert {"notes.md", "more.md", "README.md", "existing/user-pinned.txt"} \
            <= set(before["additionalFiles"])
        listed = list_auto_added(chat_env["chat_id"], chat_env["project_root"])
        assert [f["path"] for f in listed["files"]] == ["notes.md", "more.md"]

        out = clear_auto_added(chat_env["chat_id"], chat_env["project_root"])
        assert out["removed"] == ["notes.md", "more.md"]
        after = _read_chat(chat_env)
        assert after["additionalFiles"] == ["existing/user-pinned.txt", "README.md"]
        assert _auto(after) == []
        assert after["_modelAddedFiles"] == ["README.md"]
        assert after["_version"] >= before["_version"]

    def test_cleared_files_leave_the_prompt_merge(self, chat_env, writable):
        from app.utils.auto_context import clear_auto_added
        from app.utils.chat_context_files import get_model_pinned_files
        _file_write(path="notes.md", content="# notes\n")
        assert "notes.md" in get_model_pinned_files(chat_env["chat_id"])
        clear_auto_added(chat_env["chat_id"], chat_env["project_root"])
        assert "notes.md" not in get_model_pinned_files(chat_env["chat_id"])

    def test_clear_leaves_tracked_files_tracked(self, chat_env, writable, small_limit):
        from app.utils.auto_context import clear_auto_added
        _file_write(path="big.md", content="word " * 400)
        assert "big.md" in _tracked(_read_chat(chat_env))
        clear_auto_added(chat_env["chat_id"], chat_env["project_root"])
        assert "big.md" in _tracked(_read_chat(chat_env))

    def test_clear_with_nothing_to_clear_does_not_write(self, chat_env):
        from app.utils.auto_context import clear_auto_added
        before = chat_env["chat_file"].read_text()
        out = clear_auto_added(chat_env["chat_id"], chat_env["project_root"])
        assert out == {"removed": [], "tokens": 0}
        assert chat_env["chat_file"].read_text() == before

    def test_unknown_conversation_is_none(self, chat_env):
        from app.utils.auto_context import clear_auto_added, list_auto_added
        assert clear_auto_added("no-such-chat", chat_env["project_root"]) is None
        assert list_auto_added("no-such-chat", chat_env["project_root"]) is None

    def test_a_file_written_after_a_clear_is_added_again(self, chat_env, writable):
        from app.utils.auto_context import clear_auto_added
        _file_write(path="notes.md", content="# notes\n")
        clear_auto_added(chat_env["chat_id"], chat_env["project_root"])
        _file_write(path="notes.md", content="# notes v2\n")
        chat = _read_chat(chat_env)
        assert chat["additionalFiles"].count("notes.md") == 1
        assert _auto(chat) == ["notes.md"]


class TestClearRoute:
    """Routes in app/api/chats.py over the two functions above."""

    @pytest.fixture(autouse=True)
    def _route_home(self, chat_env, monkeypatch):
        # app.api.chats binds get_ziya_home at import; chat_env patches only
        # app.utils.paths, which reaches the routes only if the module is
        # first imported after the patch.
        monkeypatch.setattr("app.api.chats.get_ziya_home",
                            lambda: chat_env["ziya_home"])

    def test_get_then_delete(self, chat_env, writable):
        from app.api import chats as api
        _file_write(path="notes.md", content="# notes\n")
        got = api.get_chat_auto_context(chat_env["project_id"], chat_env["chat_id"])
        assert [f["path"] for f in got["files"]] == ["notes.md"]
        out = api.clear_chat_auto_context(chat_env["project_id"], chat_env["chat_id"])
        assert out["removed"] == ["notes.md"]
        assert "notes.md" not in _read_chat(chat_env)["additionalFiles"]
        assert api.get_chat_auto_context(
            chat_env["project_id"], chat_env["chat_id"])["files"] == []

    def test_unknown_chat_is_404(self, chat_env):
        from fastapi import HTTPException
        from app.api import chats as api
        for fn in (api.get_chat_auto_context, api.clear_chat_auto_context):
            with pytest.raises(HTTPException) as exc:
                fn(chat_env["project_id"], "no-such-chat")
            assert exc.value.status_code == 404
            # The chat, not the project: the project lookup succeeded.
            assert exc.value.detail == "Chat not found"

    def test_unknown_project_is_404(self, chat_env):
        from fastapi import HTTPException
        from app.api import chats as api
        with pytest.raises(HTTPException) as exc:
            api.clear_chat_auto_context("no-such-project", chat_env["chat_id"])
        assert (exc.value.status_code, exc.value.detail) == (404, "Project not found")


class TestAggregateBudget:
    BODY = "word " * 400

    def _budget(self, monkeypatch, value):
        monkeypatch.setattr(
            "app.utils.chat_context_files.resolve_auto_add_aggregate_budget",
            lambda *a, **kw: value)

    def test_a_file_past_the_budget_is_tracked_not_added(self, chat_env, writable, monkeypatch):
        first = _file_write(path="a.md", content=self.BODY)
        size = first["auto_context"]["tokens"]
        assert first["auto_context"]["tier"] == "included" and size > 0
        self._budget(monkeypatch, size + size // 2)       # room for one, not two
        second = _file_write(path="b.md", content=self.BODY)
        assert second["auto_context"]["tier"] == "tracked"
        chat = _read_chat(chat_env)
        assert "b.md" not in chat["additionalFiles"]
        assert _auto(chat) == ["a.md"]
        assert _tracked(chat)["b.md"]["reason"] == "budget"

    def test_the_same_writes_are_both_added_with_the_budget_off(self, chat_env, writable, monkeypatch):
        """Control for the test above: the budget is what tracked b.md."""
        self._budget(monkeypatch, 0)
        _file_write(path="a.md", content=self.BODY)
        second = _file_write(path="b.md", content=self.BODY)
        assert second["auto_context"]["tier"] == "included"
        assert _auto(_read_chat(chat_env)) == ["a.md", "b.md"]

    def test_clearing_frees_the_budget(self, chat_env, writable, monkeypatch):
        from app.utils.auto_context import clear_auto_added
        size = _file_write(path="a.md", content=self.BODY)["auto_context"]["tokens"]
        self._budget(monkeypatch, size + size // 2)
        assert _file_write(path="b.md", content=self.BODY)["auto_context"]["tier"] == "tracked"
        clear_auto_added(chat_env["chat_id"], chat_env["project_root"])
        again = _file_write(path="b.md", content=self.BODY + "x")
        assert again["auto_context"]["tier"] == "included"
        chat = _read_chat(chat_env)
        assert _auto(chat) == ["b.md"] and "b.md" not in _tracked(chat)

    def test_user_and_model_files_do_not_count_against_it(self, chat_env, writable, monkeypatch):
        from app.mcp.tools.context_management import ContextAddFileTool
        (Path(chat_env["project_root"]) / "pinned.md").write_text(self.BODY * 3)
        assert run(ContextAddFileTool().execute(path="pinned.md")).get("success")
        size = _file_write(path="a.md", content=self.BODY)["auto_context"]["tokens"]
        self._budget(monkeypatch, size * 2 + size // 2)
        assert _file_write(path="b.md", content=self.BODY)["auto_context"]["tier"] == "included"

    def test_size_reason_is_recorded_for_an_oversized_file(self, chat_env, writable, small_limit):
        _file_write(path="big.md", content=self.BODY)
        assert _tracked(_read_chat(chat_env))["big.md"]["reason"] == "size"

    def test_budget_setting_is_read_from_the_project(self, chat_env):
        from app.utils.chat_context_files import resolve_auto_add_aggregate_budget
        assert resolve_auto_add_aggregate_budget(chat_env["project_root"]) == 100000
        pj = chat_env["ziya_home"] / "projects" / chat_env["project_id"] / "project.json"
        rec = json.loads(pj.read_text())
        rec["settings"]["contextManagement"] = {"auto_add_aggregate_budget": 777}
        pj.write_text(json.dumps(rec))
        assert resolve_auto_add_aggregate_budget(chat_env["project_root"]) == 777
