"""Peer files (app/utils/peer_files.py, design/context-scopes.md step 3).

A conversation in a tree is shown, as handles, the files the other
conversations in the tree wrote.  Real chat records and the real write and
prompt-assembly entry points; assertions are on the record, the index file
and the assembled prompt.
"""
import json
import os
from pathlib import Path

import pytest

from app.storage.chats import ChatStorage
from app.utils import context_budget as cb
from app.utils import peer_files as pf
from app.utils.auto_context import record_conversation_write
from app.utils.chat_context_files import describe_context_files

from tests.test_context_selection_tools import env, _record  # noqa: F401 -- env is a fixture


def _storage(env):
    return ChatStorage(env["chat_file"].parent.parent)


def _member(env, cid, parent, title, root=None, **extra):
    """A conversation in the tree rooted at the fixture's conversation."""
    rec = {"id": cid, "title": title, "messages": [], "additionalFiles": [],
           "contextIds": [], "skillIds": [], "groupId": None, "createdAt": 1, "lastActiveAt": 1,
           "spawnedBy": parent, "branchedFrom": parent,
           "lineageRootId": root or env["cid"], **extra}
    (env["chat_file"].parent / f"{cid}.json").write_text(json.dumps(rec))
    return rec


def _rec(env, cid):
    return json.loads((env["chat_file"].parent / f"{cid}.json").read_text())


def _write(env, cid, rel, text="x = 1\n"):
    path = Path(env["root"]) / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text)
    return record_conversation_write(cid, env["root"], str(path), None, "file_write")


def _notice(env, cid, files=()):
    return cb.apply_for_turn(cid, list(files), "", [], project_root=env["root"],
                             limit=100_000, other_tokens=0)


@pytest.fixture
def tree(env):
    _member(env, "kidA", env["cid"], "Direction A")
    _member(env, "kidB", env["cid"], "Direction B")
    return env


def test_a_siblings_file_is_a_handle_for_the_other_sibling_not_content(tree):
    assert _write(tree, "kidA", "out/a_result.md")["tier"] == "included"
    files, notice = _notice(tree, "kidB")
    assert files == []                                           # no content
    assert "Peer files:" in notice
    assert '- out/a_result.md (' in notice and 'written by "Direction A" just now' in notice
    assert "out/a_result.md" not in _rec(tree, "kidB")["additionalFiles"]
    # The writer holds it as content and is not told about its own file.
    assert "out/a_result.md" in _rec(tree, "kidA")["additionalFiles"]
    assert "Peer files:" not in _notice(tree, "kidA", ["out/a_result.md"])[1]
    # The parent sees it too.
    assert "out/a_result.md" in _notice(tree, tree["cid"])[1]


def test_a_file_too_large_to_include_is_still_a_peer_file(tree, monkeypatch):
    monkeypatch.setattr("app.utils.chat_context_files.resolve_auto_add_token_limit",
                        lambda *a, **k: 5)
    assert _write(tree, "kidA", "big.md", "word " * 400)["tier"] == "tracked"
    assert "- big.md (" in _notice(tree, "kidB")[1]


def test_a_peer_file_already_held_is_not_listed_twice(tree):
    _write(tree, "kidA", "shared.py")
    assert "shared.py" not in _notice(tree, "kidB", ["shared.py"])[1]      # in context
    rec = _rec(tree, "kidB")
    rec["_contextHandles"] = {"shared.py": {"reason": "inherited"}}
    (tree["chat_file"].parent / "kidB.json").write_text(json.dumps(rec))
    notice = _notice(tree, "kidB")[1]
    assert notice.count("shared.py") == 1 and "Peer files:" not in notice  # as a handle


def test_a_conversation_outside_any_tree_keeps_no_index(env):
    _write(env, env["cid"], "solo.py")
    assert not pf.index_path(_storage(env), env["cid"]).exists()
    assert not (env["chat_file"].parent.parent / "lineage").exists()
    # Control: once it has spawned, its writes are recorded.
    assert pf.ensure_index(_storage(env), env["cid"]) is True
    _write(env, env["cid"], "solo2.py")
    assert set(pf._read(_storage(env), env["cid"])) == {"solo2.py"}


def test_parent_children_and_siblings_come_before_cousins_newest_first(tree):
    _member(tree, "cousin", "kidA", "Under A")
    _member(tree, "mykid", "kidB", "Under B")
    st = _storage(tree)
    for n, (cid, rel) in enumerate([("cousin", "c.py"), ("kidA", "a_old.py"),
                                    (tree["cid"], "p.py"), ("mykid", "k.py"), ("kidA", "a_new.py")]):
        (Path(tree["root"]) / rel).write_text("x\n")
        assert pf.record_write(st, _rec(tree, cid), rel, 10, str(Path(tree["root"]) / rel), now=1000 + n)
    order = [e["path"] for e in pf.peers_for(st, _rec(tree, "kidB"), tree["root"])]
    assert order == ["a_new.py", "k.py", "p.py", "a_old.py", "c.py"]


def test_a_deleted_file_is_not_listed_and_the_latest_writer_is_named(tree):
    _write(tree, "kidA", "gone.py")
    _write(tree, "kidA", "kept.py")
    _write(tree, tree["cid"], "kept.py")
    os.remove(Path(tree["root"]) / "gone.py")
    notice = _notice(tree, "kidB")[1]
    assert "gone.py" not in notice
    assert '- kept.py (' in notice and 'written by "t"' in notice        # the fixture's title
    assert pf._read(_storage(tree), tree["cid"])["kept.py"]["writes"] == 2


def test_the_list_is_capped_at_fifty_lines(tree):
    entries = [{"path": f"f{n}.py", "tokens": 1, "title": "A", "at": n} for n in range(57)]
    text = pf.format_notice(entries, now=10**6)
    assert pf.MAX_LINES == 50 and text.count("\n- ") == 50
    assert "... and 7 more (context_list_files lists all)" in text
    assert pf.format_notice([]) == ""


def test_context_list_files_reports_peer_files_as_handles(tree):
    _write(tree, "kidA", "out/a_result.md")
    view = describe_context_files(_rec(tree, "kidB"), [], tree["root"])
    assert view["files"] == []
    assert [(h["path"], h["reason"], h["written_by"]) for h in view["handles"]] == \
        [("out/a_result.md", "peer", "Direction A")]
    # Not for the writer.
    assert describe_context_files(_rec(tree, "kidA"), [], tree["root"])["handles"] == []


def test_a_failure_does_not_fail_the_write_or_the_turn(tree, monkeypatch):
    def boom(*a, **k):
        raise RuntimeError("x")
    monkeypatch.setattr(pf, "index_path", boom)
    assert _write(tree, "kidA", "ok.py")["tier"] == "included"
    assert _notice(tree, "kidB") == ([], "")


def test_the_peer_line_reaches_the_assembled_prompt_without_the_content(tree, monkeypatch):
    import app.server as server
    from app.context import set_conversation_id
    _write(tree, "kidA", "out/a_result.md", "PEER_CONTENT_MARKER = 1\n")
    set_conversation_id("kidB")
    messages = server.build_messages_for_streaming("what did A find?", [], [], "kidB")
    texts = []
    for m in messages:
        c = m["content"] if isinstance(m, dict) else getattr(m, "content", "")
        texts.append(c if isinstance(c, str) else "\n".join(
            b.get("text", "") for b in c if isinstance(b, dict)))
    assert "- out/a_result.md (" in texts[-1]
    assert not any("PEER_CONTENT_MARKER" in t for t in texts)
    assert "Peer files:" not in texts[0]                          # not in the cached system prompt
