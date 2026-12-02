"""
The context estimate prices the files a turn sends, not only the tab's
checked keys.

The defect (2026-11-20): a conversation's token bar read "files 0" and 29%
of the limit, with a red outline, while the provider rejected its sends as
over 1M tokens.  ``build_messages_for_streaming`` merges the chat record's
``additionalFiles`` (files the conversation wrote, ``context_add_file``, a
spawned child's inherited copy) into every prompt; POST
/api/context-estimate priced only the ``files`` in the request body.

``files_for_turn`` is the one rule for both.  The route test is the seam:
it fails until the route calls the helper.
"""
import json

import pytest

from tests.test_context_management_tools import chat_env, _read_chat  # noqa: F401  (fixture)
from app.utils.chat_context_files import EXCLUDED_FIELD, files_for_turn


def _set(env, **fields):
    rec = _read_chat(env)
    rec.update(fields)
    env["chat_file"].write_text(json.dumps(rec))


class TestFilesForTurn:
    def test_record_files_are_added_after_the_selection(self, chat_env):
        _set(chat_env, additionalFiles=["src/main.py", "README.md"])
        files, from_record, dropped = files_for_turn(chat_env["chat_id"], ["README.md"])
        assert files == ["README.md", "src/main.py"]
        assert from_record == ["src/main.py"]
        assert dropped == []

    def test_files_the_model_removed_are_left_out(self, chat_env):
        _set(chat_env, additionalFiles=[], **{EXCLUDED_FIELD: ["README.md"]})
        files, from_record, dropped = files_for_turn(
            chat_env["chat_id"], ["README.md", "src/main.py"])
        assert (files, from_record, dropped) == (["src/main.py"], [], ["README.md"])

    def test_a_record_file_is_never_dropped_by_an_exclusion(self, chat_env):
        # Same order as the prompt builder: exclude, then merge.
        _set(chat_env, additionalFiles=["README.md"], **{EXCLUDED_FIELD: ["README.md"]})
        files, _, dropped = files_for_turn(chat_env["chat_id"], ["README.md"])
        assert files == ["README.md"] and dropped == ["README.md"]

    def test_no_conversation_or_no_record_is_the_selection(self, chat_env):
        assert files_for_turn(None, ["a.py", "", 3]) == (["a.py"], [], [])
        assert files_for_turn("no-such-chat", ["a.py"]) == (["a.py"], [], [])

    def test_it_matches_what_the_prompt_builder_merges(self):
        """The helper and build_messages_for_streaming apply the same two
        steps in the same order."""
        import inspect
        import app.server as server
        from app.utils import chat_context_files as ccf
        prompt = inspect.getsource(server.build_messages_for_streaming)
        helper = inspect.getsource(ccf.files_for_turn)
        for src in (prompt, helper):
            assert src.index("apply_context_exclusions(") < src.index("merge_context_files(")
            assert "get_model_pinned_files(conversation_id)" in src
            assert "get_context_exclusions(conversation_id)" in src


class TestRoute:
    @pytest.fixture
    def client(self, chat_env, monkeypatch):
        from fastapi import FastAPI
        from fastapi.testclient import TestClient
        from app.routes import token_routes
        # The request runs on another thread: the root comes from the env.
        monkeypatch.setenv("ZIYA_USER_CODEBASE_DIR", chat_env["project_root"])
        monkeypatch.setattr(token_routes, "_current_tool_definitions",
                            lambda *a, **k: ([], [], []))
        monkeypatch.setattr(token_routes, "_resolve_model_identity",
                            lambda m: ("us.anthropic.claude-fable-5-1", "claude"))
        app = FastAPI()
        app.include_router(token_routes.router)
        return TestClient(app)

    def _post(self, client, **body):
        r = client.post("/api/context-estimate", json=body)
        assert r.status_code == 200, r.text
        return r.json()

    def test_record_files_are_priced_with_nothing_checked(self, chat_env, client):
        """The reported case: an empty selection, files on the record."""
        _set(chat_env, additionalFiles=["src/main.py"])
        # Control: without the conversation, nothing is priced.
        bare = self._post(client, files=[])
        assert bare["file_tokens"] == 0 and bare["files"] == []
        body = self._post(client, files=[], conversation_id=chat_env["chat_id"])
        assert [f["path"] for f in body["files"]] == ["src/main.py"]
        assert body["file_tokens"] > 0
        assert body["conversation_files"] == ["src/main.py"]
        assert body["conversation_file_tokens"] == body["file_tokens"]

    def test_a_file_in_both_is_priced_once(self, chat_env, client):
        _set(chat_env, additionalFiles=["src/main.py"])
        alone = self._post(client, files=["src/main.py"])
        both = self._post(client, files=["src/main.py"], conversation_id=chat_env["chat_id"])
        assert both["file_tokens"] == alone["file_tokens"] > 0
        assert both["conversation_files"] == []
        assert both["conversation_file_tokens"] == 0

    def test_a_removed_selection_is_not_priced(self, chat_env, client):
        _set(chat_env, additionalFiles=[], **{EXCLUDED_FIELD: ["src/main.py"]})
        body = self._post(client, files=["src/main.py", "README.md"],
                          conversation_id=chat_env["chat_id"])
        assert [f["path"] for f in body["files"]] == ["README.md"]
        assert body["excluded_files"] == ["src/main.py"]
