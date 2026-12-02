"""
The model can see the files a turn is built from and remove any of them.

Before this, ``context_list_files`` showed only the chat record's
``additionalFiles``; the files selected in the window's file tree, which
are most of a turn's context, were not listed, and ``context_remove_file``
refused every file the model had not added itself.

A selected file cannot be unchecked from the server: the selection is the
browser tab's and arrives with each turn.  A removal is therefore recorded
on the chat record (``_modelRemovedFiles``) and the prompt builder leaves
the file out for that conversation; the tab on screen unchecks it, and once
a turn arrives without it the record is forgotten, so the user checking it
again brings it back.

Three layers are covered: the helpers (pure), the record functions against
a real ChatStorage, and the tools plus the two server call sites.
"""

import asyncio
import inspect
import json
import os
import time
from unittest.mock import patch

import pytest

from app.utils import chat_spawn
from app.utils.chat_context_files import (
    EXCLUDED_FIELD,
    apply_context_exclusions,
    clear_context_exclusion,
    describe_context_files,
    file_owner,
    get_context_exclusions,
    reconcile_context_exclusions,
    removal_candidates,
    remove_from_context,
)


def _chat(**over):
    chat = {"id": "c", "additionalFiles": ["m.py", "a.py", "u.py"],
            "_modelAddedFiles": ["m.py"], "_autoAddedFiles": ["a.py"]}
    chat.update(over)
    return chat


# ── helpers ───────────────────────────────────────────────────────────────

class TestRemoveFromContext:
    def test_owner_is_reported_for_each_kind(self):
        chat = _chat()
        assert [file_owner(chat, p) for p in ("m.py", "a.py", "u.py", "x.py")] == [
            "model", "auto", "user", "user"]

    @pytest.mark.parametrize("path,owner", [("m.py", "model"), ("a.py", "auto"),
                                            ("u.py", "user")])
    def test_a_record_file_of_any_owner_is_removed(self, path, owner):
        chat = _chat()
        out = remove_from_context(chat, [], [path])
        assert out == {"path": path, "owner": owner, "on_record": True,
                       "in_selection": False}
        assert path not in chat["additionalFiles"]
        assert path not in chat["_modelAddedFiles"] + chat["_autoAddedFiles"]
        assert len(chat["additionalFiles"]) == 2
        # Not selected in the window: nothing to exclude.
        assert not chat.get(EXCLUDED_FIELD)

    def test_a_selected_file_is_excluded_not_lost(self):
        chat = _chat()
        out = remove_from_context(chat, ["sel.py", "other.py"], ["sel.py"])
        assert out == {"path": "sel.py", "owner": "user", "on_record": False,
                       "in_selection": True}
        assert chat[EXCLUDED_FIELD] == ["sel.py"]
        assert chat["additionalFiles"] == ["m.py", "a.py", "u.py"]

    def test_a_file_in_both_places_leaves_both(self):
        # context_add_file checks the file in the tab too, so a model-added
        # file is usually also in the selection.  Removing it from the
        # record alone left the tab sending it.
        chat = _chat()
        out = remove_from_context(chat, ["m.py"], ["m.py"])
        assert out["on_record"] and out["in_selection"] and out["owner"] == "model"
        assert "m.py" not in chat["additionalFiles"]
        assert chat[EXCLUDED_FIELD] == ["m.py"]

    def test_unknown_file_changes_nothing(self):
        chat = _chat()
        before = json.dumps(chat, sort_keys=True)
        assert remove_from_context(chat, ["sel.py"], ["nope.py"]) is None
        assert json.dumps(chat, sort_keys=True) == before

    def test_an_already_removed_selection_is_not_in_context(self):
        chat = _chat(**{EXCLUDED_FIELD: ["sel.py"]})
        assert remove_from_context(chat, ["sel.py"], ["sel.py"]) is None
        assert chat[EXCLUDED_FIELD] == ["sel.py"]

    def test_candidates_cover_dot_slash_and_absolute(self, tmp_path):
        root = tmp_path / "proj"
        (root / ".ziya").mkdir(parents=True)
        (root / "src").mkdir()
        assert "src/x.py" in removal_candidates("./src/x.py", str(root))
        assert "src/x.py" in removal_candidates(str(root / "src" / "x.py"), str(root))
        # str.lstrip("./") turned this into "ziya/n.md".
        cands = removal_candidates(".ziya/n.md", str(root))
        assert cands[0] == ".ziya/n.md" and "ziya/n.md" not in cands
        # Outside the project: no relative spelling is invented.
        assert removal_candidates("/elsewhere/y.py", str(root)) == ["/elsewhere/y.py"]

    def test_adding_back_clears_the_exclusion(self):
        chat = _chat(**{EXCLUDED_FIELD: ["sel.py", "keep.py"]})
        assert clear_context_exclusion(chat, "sel.py") is True
        assert chat[EXCLUDED_FIELD] == ["keep.py"]
        assert clear_context_exclusion(chat, "sel.py") is False


class TestDescribeContextFiles:
    def test_record_and_selection_are_listed_once_each(self, tmp_path):
        (tmp_path / "pkg").mkdir()
        (tmp_path / "sel.py").write_text("x = 1\n" * 400)
        chat = _chat(**{EXCLUDED_FIELD: ["gone.py"]})
        view = describe_context_files(
            chat, ["m.py", "sel.py", "pkg", "gone.py", "sel.py"], str(tmp_path))
        by = {f["path"]: f for f in view["files"]}
        assert [f["path"] for f in view["files"]] == ["m.py", "a.py", "u.py", "sel.py"]
        assert by["m.py"]["owner"] == "model" and by["m.py"]["source"] == "conversation"
        assert by["sel.py"] == {"path": "sel.py", "owner": "user", "source": "selection",
                                "removable": True, "tokens": by["sel.py"]["tokens"]}
        assert by["sel.py"]["tokens"] > 0
        assert all(f["removable"] for f in view["files"])
        # A checked folder is not a file that is sent; a removed file is
        # reported separately.
        assert "pkg" not in by and "gone.py" not in by
        assert view["removed"] == ["gone.py"]
        assert view["tokens"] == sum(f["tokens"] for f in view["files"])

    def test_no_selection_lists_the_record_alone(self, tmp_path):
        view = describe_context_files(_chat(), [], str(tmp_path))
        assert [f["path"] for f in view["files"]] == ["m.py", "a.py", "u.py"]
        assert view["removed"] == []


class TestApplyExclusions:
    def test_excluded_paths_are_dropped_in_order(self):
        kept, dropped = apply_context_exclusions(["a", "b", "c"], ["b", "zz"])
        assert (kept, dropped) == (["a", "c"], ["b"])

    def test_nothing_excluded_keeps_everything(self):
        assert apply_context_exclusions(["a", "b"], []) == (["a", "b"], [])
        assert apply_context_exclusions(None, None) == ([], [])


# ── the record ────────────────────────────────────────────────────────────

@pytest.fixture
def env(tmp_path, monkeypatch):
    root = tmp_path / "project"
    (root / "src").mkdir(parents=True)
    (root / "src" / "main.py").write_text("line\n" * 50)
    (root / "README.md").write_text("# Hello\n")
    (root / "notes.txt").write_text("n\n")
    home = tmp_path / "ziya_home"
    pid = "p_sel_" + os.urandom(4).hex()
    pdir = home / "projects" / pid
    (pdir / "chats").mkdir(parents=True)
    now = int(time.time() * 1000)
    (pdir / "project.json").write_text(json.dumps({
        "id": pid, "name": "P", "path": str(root.resolve()),
        "createdAt": now, "lastAccessedAt": now,
        "settings": {"defaultContextIds": [], "defaultSkillIds": []}}))
    (home / "projects" / "_path_index.json").write_text(
        json.dumps({str(root.resolve()): pid}))
    cid = "c_sel_" + os.urandom(4).hex()
    chat_file = pdir / "chats" / f"{cid}.json"
    chat_file.write_text(json.dumps({
        "id": cid, "title": "t", "groupId": None, "contextIds": [], "skillIds": [],
        "additionalFiles": ["notes.txt"], "additionalPrompt": None, "messages": [],
        "createdAt": now, "lastActiveAt": now}))
    monkeypatch.setattr("app.utils.paths.get_ziya_home", lambda: home)
    monkeypatch.setattr(
        "app.plugins.data_retention.get_retention_enforcer",
        lambda: type("X", (), {"is_expired": lambda *a, **kw: False})(),
        raising=False)
    from app.context import set_conversation_id, set_project_root
    set_conversation_id(cid)
    set_project_root(str(root.resolve()))
    chat_spawn._reset_for_tests()
    yield {"root": str(root.resolve()), "cid": cid, "chat_file": chat_file}
    chat_spawn._reset_for_tests()


def _record(env):
    return json.loads(env["chat_file"].read_text())


def _set(env, **fields):
    rec = _record(env)
    rec.update(fields)
    env["chat_file"].write_text(json.dumps(rec))


class TestExclusionRecord:
    def test_read_is_empty_without_the_field_or_the_record(self, env):
        assert get_context_exclusions(env["cid"], env["root"]) == []
        assert get_context_exclusions("no-such-chat", env["root"]) == []
        assert get_context_exclusions(None, env["root"]) == []

    def test_read_returns_what_is_stored(self, env):
        _set(env, **{EXCLUDED_FIELD: ["README.md", 7, ""]})
        assert get_context_exclusions(env["cid"], env["root"]) == ["README.md"]

    def test_still_selected_stays_excluded(self, env):
        # A tab that is not showing the conversation never unchecks.
        _set(env, **{EXCLUDED_FIELD: ["README.md"]})
        assert reconcile_context_exclusions(
            env["cid"], ["README.md", "src/main.py"], env["root"]) == []
        assert _record(env)[EXCLUDED_FIELD] == ["README.md"]

    def test_unchecked_in_the_window_is_forgotten_so_a_recheck_works(self, env):
        _set(env, **{EXCLUDED_FIELD: ["README.md", "src/main.py"]})
        cleared = reconcile_context_exclusions(env["cid"], ["src/main.py"], env["root"])
        assert cleared == ["README.md"]
        assert _record(env)[EXCLUDED_FIELD] == ["src/main.py"]
        # The user checks it again: it is sent, and nothing drops it.
        files, dropped = apply_context_exclusions(
            ["README.md"], get_context_exclusions(env["cid"], env["root"]))
        assert files == ["README.md"] and dropped == []

    def test_no_exclusions_writes_nothing(self, env):
        before = env["chat_file"].read_text()
        assert reconcile_context_exclusions(env["cid"], [], env["root"]) == []
        assert env["chat_file"].read_text() == before

    def test_unknown_conversation_is_not_created(self, env):
        assert reconcile_context_exclusions("ghost", ["a"], env["root"]) == []
        assert not (env["chat_file"].parent / "ghost.json").exists()


# ── the tools ─────────────────────────────────────────────────────────────

def run(coro):
    return asyncio.get_event_loop().run_until_complete(coro)


class TestTools:
    def _tools(self):
        from app.mcp.tools.context_management import (
            ContextAddFileTool, ContextListFilesTool, ContextRemoveFileTool)
        return ContextAddFileTool(), ContextRemoveFileTool(), ContextListFilesTool()

    def test_list_shows_the_window_selection(self, env):
        _, _, lst = self._tools()
        chat_spawn.note_turn_files(env["cid"], ["src/main.py", "src", "README.md"])
        out = run(lst.execute())
        by = {f["path"]: f for f in out["files"]}
        assert set(by) == {"notes.txt", "src/main.py", "README.md"}
        assert by["src/main.py"]["source"] == "selection"
        assert by["src/main.py"]["owner"] == "user"
        assert by["notes.txt"]["source"] == "conversation"
        assert out["count"] == 3 and out["removed"] == []
        assert out["tokens"] >= by["src/main.py"]["tokens"] > 0

    def test_remove_a_selected_file_then_it_is_gone_from_the_list(self, env):
        _, rm, lst = self._tools()
        chat_spawn.note_turn_files(env["cid"], ["src/main.py", "README.md"])
        out = run(rm.execute(path="./src/main.py"))
        # success + path is what the browser unchecks on.
        assert out["success"] is True and out["path"] == "src/main.py"
        assert out["owner"] == "user"
        assert _record(env)[EXCLUDED_FIELD] == ["src/main.py"]
        listed = run(lst.execute())
        assert [f["path"] for f in listed["files"]] == ["notes.txt", "README.md"]
        assert listed["removed"] == ["src/main.py"]
        # A second removal has nothing to remove.
        again = run(rm.execute(path="src/main.py"))
        assert again.get("error") is True

    def test_remove_a_user_file_on_the_record(self, env):
        # The case design/auto-context-tiers.md left open: files a spawned
        # child inherits carry no owner and nothing could remove them.
        _, rm, _ = self._tools()
        out = run(rm.execute(path="notes.txt"))
        assert out["success"] is True and out["owner"] == "user"
        rec = _record(env)
        assert rec["additionalFiles"] == []
        assert not rec.get(EXCLUDED_FIELD)

    def test_add_brings_a_removed_file_back(self, env):
        add, rm, lst = self._tools()
        chat_spawn.note_turn_files(env["cid"], ["README.md"])
        run(rm.execute(path="README.md"))
        assert _record(env)[EXCLUDED_FIELD] == ["README.md"]
        out = run(add.execute(path="README.md"))
        assert out["success"] is True
        rec = _record(env)
        assert rec[EXCLUDED_FIELD] == []
        assert "README.md" in rec["additionalFiles"]
        paths = [f["path"] for f in run(lst.execute())["files"]]
        assert paths.count("README.md") == 1

    def test_unknown_file_is_refused_and_nothing_is_written(self, env):
        _, rm, _ = self._tools()
        before = env["chat_file"].read_text()
        out = run(rm.execute(path="src/nope.py"))
        assert out.get("error") is True
        assert "not in the conversation context" in out["message"].lower()
        assert env["chat_file"].read_text() == before


# ── the server call sites ─────────────────────────────────────────────────

class TestServerWiring:
    def test_prompt_builder_drops_excluded_files_before_merging_the_record(self):
        import app.server as server
        src = inspect.getsource(server.build_messages_for_streaming)
        drop = src.index("apply_context_exclusions(files")
        merge = src.index("merge_context_files(files")
        assert "get_context_exclusions(conversation_id)" in src
        # Before the merge: a file on the record is never dropped.
        assert drop < merge

    def test_prompt_builder_records_the_selection_for_every_caller(self):
        import app.server as server
        src = inspect.getsource(server.build_messages_for_streaming)
        assert src.index("note_turn_files(conversation_id, files)") < src.index(
            "apply_context_exclusions(files")

    def test_a_window_turn_reconciles_and_a_server_turn_does_not(self):
        import app.server as server
        src = inspect.getsource(server.stream_chunks)
        at = src.index("reconcile_context_exclusions, conversation_id, files")
        gate = src[src.rindex("\n    if ", 0, at):at]
        assert "server_started" in gate and "_background" in gate
        assert at < src.index("build_messages_for_streaming")

    def test_bulk_sync_keeps_the_exclusion_list(self):
        from app.api import chats
        src = inspect.getsource(chats.bulk_sync_chats)
        at = src.index("for _sk in (")
        assert EXCLUDED_FIELD in src[at:src.index(")", at)]
