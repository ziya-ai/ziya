"""The file selection belongs to the conversation
(app/utils/conversation_selection.py, design/context-scopes.md step 4).

Before: a turn's files were whatever the sending browser tab had checked,
so they differed by window and a server-started turn had none.
"""
import inspect
import json
from pathlib import Path

import pytest

from app.utils import chat_spawn
from app.utils import context_budget as cb
from app.utils import conversation_selection as cs
from app.utils.chat_context_files import remove_from_context

from tests.test_context_selection_tools import env, _record  # noqa: F401 -- env is a fixture

ROOT = Path(__file__).resolve().parents[1]


@pytest.fixture(autouse=True)
def _clean():
    cs._reset_for_tests()
    chat_spawn._reset_for_tests()
    yield
    cs._reset_for_tests()
    chat_spawn._reset_for_tests()


def _set(env, **fields):
    rec = _record(env)
    rec.update(fields)
    env["chat_file"].write_text(json.dumps(rec))


def _turn(env, files, **config):
    return cs.resolve_turn_files(env["cid"], files,
                                 {"config": {"project_root": env["root"], **config}})


def _marked(env, files, **sel):
    return _turn(env, files, selection={"conversation_id": env["cid"], "files": files, **sel})


# ── adoption, and independence from the sending window ────────────────────

def test_the_first_window_turn_is_adopted_as_the_selection(env):
    assert cs.get_selection(_record(env)) is None
    assert _turn(env, ["README.md", "src/main.py"]) == ["README.md", "src/main.py"]
    assert _record(env)["_selectedFiles"] == ["README.md", "src/main.py"]


def test_another_windows_files_do_not_reach_a_conversation_with_a_selection(env):
    _set(env, _selectedFiles=["README.md"])
    # A window that is not showing this conversation, or an older client.
    assert _turn(env, ["src/main.py", "other.py"]) == ["README.md"]
    assert _record(env)["_selectedFiles"] == ["README.md"]
    # An empty selection is a selection.
    _set(env, _selectedFiles=[])
    assert _turn(env, ["src/main.py"]) == []


def test_a_server_started_turn_is_built_from_the_stored_selection(env):
    _set(env, _selectedFiles=["README.md"])
    assert _turn(env, [], server_started=True) == ["README.md"]
    assert _turn(env, [], background=True) == ["README.md"]


def test_a_server_started_turn_adopts_nothing_and_falls_back_to_the_last_window(env):
    chat_spawn.note_turn_files(env["cid"], ["src/main.py"], server_started=False)
    assert _turn(env, [], server_started=True) == ["src/main.py"]
    assert "_selectedFiles" not in _record(env)
    # Control: the same request from a window is adopted.
    assert _turn(env, []) == []
    assert _record(env)["_selectedFiles"] == []


# ── the window showing the conversation is its author ─────────────────────

def test_a_marked_turn_stores_what_the_window_has_checked(env):
    _set(env, _selectedFiles=["README.md"])
    assert _marked(env, ["src/main.py"]) == ["src/main.py"]
    assert _record(env)["_selectedFiles"] == ["src/main.py"]
    # A marker for some other conversation is not authority over this one.
    out = _turn(env, ["x.py"], selection={"conversation_id": "other", "files": ["x.py"]})
    assert out == ["src/main.py"]


def test_system_owned_record_files_and_handles_stay_out_of_the_selection(env):
    _set(env, additionalFiles=["notes.txt", "README.md"], _inheritedFiles=["README.md"],
         _contextHandles={"src/main.py": {"reason": "budget"}})
    _marked(env, ["notes.txt", "README.md", "src/main.py", "new.py"])
    rec = _record(env)
    # notes.txt is the user's on the record; the tree shows it either way.
    assert rec["_selectedFiles"] == ["notes.txt", "new.py"]
    assert rec["_inheritedFiles"] == ["README.md"] and "src/main.py" in rec["_contextHandles"]


def test_an_unchecked_file_leaves_the_record_whoever_owned_it(env):
    _set(env, additionalFiles=["notes.txt", "README.md"], _inheritedFiles=["README.md"],
         _inheritedRank={"README.md": 0}, _selectedFiles=["src/main.py"],
         _contextHandles={"old.py": {"reason": "budget"}}, _modelRemovedFiles=["old.py"])
    _marked(env, ["notes.txt"], removed=["README.md", "src/main.py", "old.py", "never.py"])
    rec = _record(env)
    assert rec["additionalFiles"] == ["notes.txt"] and rec["_inheritedFiles"] == []
    assert rec["_selectedFiles"] == ["notes.txt"]
    assert rec["_contextHandles"] == {} and rec["_modelRemovedFiles"] == []
    # Unchecked then checked again: the user's now.
    _marked(env, ["notes.txt", "old.py"])
    assert _record(env)["_selectedFiles"] == ["notes.txt", "old.py"]


# ── the window overlay ────────────────────────────────────────────────────

def test_an_overlay_changes_one_turn_and_stores_only_the_base(env):
    _set(env, additionalFiles=["notes.txt", "README.md"], _inheritedFiles=["README.md"],
         _selectedFiles=["src/main.py"], _fileTouches={"README.md": 1})
    out = _turn(env, ["notes.txt", "try.py"], selection={
        "conversation_id": env["cid"], "files": ["notes.txt", "README.md", "src/main.py"],
        "removed": ["notes.txt"],                       # ignored under an overlay
        "overlay": {"add": ["try.py"], "remove": ["README.md", "src/main.py"]}})
    assert out == ["notes.txt", "try.py"]
    rec = _record(env)
    assert rec["_selectedFiles"] == ["notes.txt", "src/main.py"]
    assert rec["additionalFiles"] == ["notes.txt", "README.md"]          # nothing removed
    # The record's README.md is merged back by the prompt builder; the
    # overlay takes it out of this turn.
    files, _ = cb.apply_for_turn(env["cid"], ["notes.txt", "try.py", "README.md"], "", [],
                                 project_root=env["root"], limit=10**6, other_tokens=0)
    assert files == ["notes.txt", "try.py"]
    # The next turn without an overlay has it again.
    _marked(env, ["notes.txt", "README.md", "src/main.py"])
    files, _ = cb.apply_for_turn(env["cid"], ["notes.txt", "README.md"], "", [],
                                 project_root=env["root"], limit=10**6, other_tokens=0)
    assert files == ["notes.txt", "README.md"]


# ── what a file tree shows, and the endpoints' functions ──────────────────

def test_the_view_is_the_selection_plus_the_record(env):
    _set(env, additionalFiles=["notes.txt", "README.md"], _autoAddedFiles=["README.md"])
    v = cs.read_selection(env["cid"], env["root"])
    assert v["selection"] is None and v["shown"] == ["notes.txt", "README.md"]
    assert v["record"] == [{"path": "notes.txt", "owner": "user"},
                           {"path": "README.md", "owner": "auto"}]
    v = cs.write_selection(env["cid"], env["root"], ["src/main.py", "README.md"], ["notes.txt"])
    assert v["selection"] == ["src/main.py"] and v["shown"] == ["src/main.py", "README.md"]
    assert _record(env)["additionalFiles"] == ["README.md"]
    assert cs.read_selection("no-such-chat", env["root"]) is None
    assert cs.write_selection("no-such-chat", env["root"], ["a"]) is None


def test_the_model_removing_a_selected_file_takes_it_off_the_stored_selection():
    chat = {"additionalFiles": [], "_selectedFiles": ["a.py", "b.py"]}
    out = remove_from_context(chat, ["a.py", "b.py"], ["a.py"])
    assert out["in_selection"] is True and chat["_selectedFiles"] == ["b.py"]


def test_a_failure_leaves_the_requests_files(env, monkeypatch):
    def boom(*a, **k):
        raise RuntimeError("x")
    monkeypatch.setattr(cs, "store", boom)
    assert _turn(env, ["a.py"]) == ["a.py"]
    assert cs.resolve_turn_files(None, ["a.py"], {}) == ["a.py"]


# ── seams in files changed by diff ────────────────────────────────────────

def test_stream_chunks_resolves_the_selection_before_anything_reads_files():
    import app.server as server
    src = inspect.getsource(server.stream_chunks)
    call = src.index("resolve_turn_files, conversation_id, files, body")
    assert call < src.index("note_turn_files(conversation_id, files")
    # The later re-read of config.files must see the resolved list.
    assert 'body.setdefault("config", {})["files"] = files' in src


def test_the_chat_endpoint_passes_the_selection_into_the_turns_config():
    src = (ROOT / "app" / "server.py").read_text()
    assert "'selection': body.get('selection')" in src


def test_the_selection_has_routes_and_survives_bulk_sync():
    chats = (ROOT / "app" / "api" / "chats.py").read_text()
    assert chats.count('/chats/{chat_id}/selection"') == 2
    assert "read_selection" in chats and "write_selection" in chats
    assert "'_selectedFiles'" in chats
