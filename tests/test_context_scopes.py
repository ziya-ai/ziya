"""Folder and project files (app/utils/context_scopes.py,
design/context-scopes.md step 5): resolved for every conversation under
them when a turn is assembled, with a per-conversation way out.
"""
import inspect
import json
from pathlib import Path

import pytest

from app.storage.chats import ChatStorage
from app.utils import chat_spawn
from app.utils import context_scopes as sc
from app.utils import conversation_selection as cs

from tests.test_context_selection_tools import env, _record  # noqa: F401 -- env is a fixture

ROOT = Path(__file__).resolve().parents[1]


@pytest.fixture(autouse=True)
def _clean():
    cs._reset_for_tests()
    chat_spawn._reset_for_tests()
    yield


@pytest.fixture
def filed(env):
    """The fixture's conversation in folder ``inner``, itself in ``outer``."""
    chats = env["chat_file"].parent
    (chats / "_groups.json").write_text(json.dumps({"version": 1, "groups": [
        {"id": "outer", "name": "Research", "createdAt": 1},
        {"id": "inner", "name": "Handoff", "parentId": "outer", "createdAt": 1},
        {"id": "other", "name": "Elsewhere", "createdAt": 1}]}))
    rec = _record(env)
    rec.update(groupId="inner", folderId="inner", additionalFiles=[])
    env["chat_file"].write_text(json.dumps(rec))
    st = ChatStorage(chats.parent)
    sc.set_files(st, "project", ["base.py"])
    sc.set_files(st, "folder", ["outer.md"], "outer")
    sc.set_files(st, "folder", ["inner.md", "base.py"], "inner")
    sc.set_files(st, "folder", ["elsewhere.md"], "other")
    env["storage"] = st
    return env


def _turn(env, files, **config):
    return cs.resolve_turn_files(env["cid"], files,
                                 {"config": {"project_root": env["root"], **config}})


def _marked(env, files, **sel):
    return _turn(env, files, selection={"conversation_id": env["cid"], "files": files, **sel})


def test_a_conversation_gets_its_folders_ancestors_and_the_projects_files(filed):
    scopes = sc.scopes_for(filed["storage"], _record(filed))
    assert scopes == {"project": ["base.py"], "folder": ["inner.md", "base.py", "outer.md"],
                      "folderOwn": ["inner.md", "base.py"], "folderId": "inner",
                      "folderName": "Handoff"}
    assert sc.scope_paths(scopes) == ["base.py", "inner.md", "outer.md"]
    # Not another folder's.
    assert "elsewhere.md" not in sc.scope_paths(scopes)


def test_every_kind_of_turn_is_built_with_them(filed):
    # A window that has none of them checked (stale), adopting.
    assert _turn(filed, ["mine.py"]) == ["mine.py", "base.py", "inner.md", "outer.md"]
    # They are not stored as the conversation's own.
    assert _record(filed)["_selectedFiles"] == ["mine.py"]
    # Server-started, and a window not showing the conversation.
    assert _turn(filed, [], server_started=True) == ["mine.py", "base.py", "inner.md", "outer.md"]
    assert _turn(filed, ["x.py"]) == ["mine.py", "base.py", "inner.md", "outer.md"]
    # The window showing it, with the tree in step.
    shown = ["mine.py", "base.py", "inner.md", "outer.md"]
    assert _marked(filed, shown) == shown
    assert _record(filed)["_selectedFiles"] == ["mine.py"]


def test_a_change_to_the_folder_reaches_the_conversation_at_its_next_turn(filed):
    _turn(filed, [])
    sc.set_files(filed["storage"], "folder", ["inner.md", "late.md"], "inner")
    assert _turn(filed, [], server_started=True) == ["base.py", "inner.md", "late.md", "outer.md"]
    sc.set_files(filed["storage"], "folder", [], "inner")
    assert _turn(filed, [], server_started=True) == ["base.py", "outer.md"]


def test_unchecking_one_leaves_it_out_of_this_conversation_only(filed):
    _marked(filed, ["base.py", "outer.md"], removed=["inner.md"])
    assert _record(filed)["_scopeExcludedFiles"] == ["inner.md"]
    assert _turn(filed, [], server_started=True) == ["base.py", "outer.md"]
    # The folder still has it.
    assert sc.scopes_for(filed["storage"], _record(filed))["folderOwn"] == ["inner.md", "base.py"]
    # Checked again: back, and still not the conversation's own.
    assert _marked(filed, ["base.py", "outer.md", "inner.md"]) == ["base.py", "outer.md", "inner.md"]
    rec = _record(filed)
    assert rec["_scopeExcludedFiles"] == [] and rec["_selectedFiles"] == []


def test_a_file_the_folder_drops_is_no_longer_left_out(filed):
    _marked(filed, ["base.py"], removed=["inner.md", "outer.md"])
    sc.set_files(filed["storage"], "folder", ["base.py"], "inner")
    _marked(filed, ["base.py"])
    assert _record(filed)["_scopeExcludedFiles"] == ["outer.md"]


def test_the_view_and_the_scope_route_function(filed):
    v = cs.read_selection(filed["cid"], filed["root"])
    assert v["shown"] == ["base.py", "inner.md", "outer.md"] and v["excluded"] == []
    assert v["scopes"]["folderName"] == "Handoff"
    v = cs.write_scope_files(filed["cid"], filed["root"], "folder", ["only.md"])
    assert v["scopes"]["folderOwn"] == ["only.md"] and v["shown"] == ["base.py", "only.md", "outer.md"]
    v = cs.write_scope_files(filed["cid"], filed["root"], "project", [])
    assert v["scopes"]["project"] == [] and "base.py" not in v["shown"]
    assert cs.write_scope_files("no-such-chat", filed["root"], "project", []) is None
    with pytest.raises(ValueError):
        cs.write_scope_files(filed["cid"], filed["root"], "tab", [])


def test_an_unfiled_conversation_has_no_folder_scope(env):
    v = cs.read_selection(env["cid"], env["root"])
    assert v["scopes"] == {"project": [], "folder": [], "folderOwn": [],
                           "folderId": None, "folderName": None}
    with pytest.raises(ValueError, match="not in a folder"):
        cs.write_scope_files(env["cid"], env["root"], "folder", ["a.py"])
    # Control: the project scope works for it.
    assert cs.write_scope_files(env["cid"], env["root"], "project", ["a.py"])["shown"] == ["notes.txt", "a.py"]


def test_a_broken_scope_file_costs_the_turn_nothing(filed, monkeypatch):
    def boom(*a, **k):
        raise RuntimeError("x")
    monkeypatch.setattr(sc, "_read", boom)
    assert _turn(filed, ["mine.py"]) == ["mine.py"]


def test_the_route_exists_and_the_exclusion_survives_bulk_sync():
    chats = (ROOT / "app" / "api" / "chats.py").read_text()
    assert '/chats/{chat_id}/scope-files"' in chats and "write_scope_files" in chats
    assert "'_scopeExcludedFiles'" in chats
