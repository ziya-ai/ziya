"""Beads in a tree several conversations share belong to the conversation
that created them, and two writers no longer lose each other's beads.

A fork, a spawned child and a handoff continuation all keep their beads on
their lineage root's record.  Before this, "the active bead" was tree-wide:
one child's no-argument ``bead_complete`` closed a sibling's thread, its
``bead_create`` parked it, and every conversation's prompt said it was
"Currently working on" whatever any of them had active.  A save also wrote
the caller's whole bead list, so a bead a sibling added in between was gone.

Seam: BeadCreateTool / BeadCompleteTool / BeadStatusTool ``.execute``, the
prompt summary and the beads API, against real chat records resolved the way
a request resolves them (project by path under ZIYA_HOME).
"""
import asyncio

import pytest

from app.models.bead import Bead, BeadTree


@pytest.fixture
def tree(tmp_path, monkeypatch):
    monkeypatch.setenv("ZIYA_HOME", str(tmp_path / "home"))
    monkeypatch.delenv("ZIYA_EPHEMERAL", raising=False)
    monkeypatch.delenv("ZIYA_EPHEMERAL_MODE", raising=False)
    repo = tmp_path / "repo"
    repo.mkdir()
    monkeypatch.setenv("ZIYA_USER_CODEBASE_DIR", str(repo))
    from app import context as ctx
    token = ctx._request_project_root.set(str(repo))
    from app.models.project import ProjectCreate
    from app.storage.chats import ChatStorage
    from app.storage.projects import ProjectStorage
    from app.utils.paths import get_project_dir, get_ziya_home
    proj = ProjectStorage(get_ziya_home()).create(ProjectCreate(path=str(repo), name="repo"))
    s = ChatStorage(get_project_dir(proj.id))

    def mk(cid, **lineage):
        rec = {"id": cid, "title": cid, "messages": [], "createdAt": 1, "lastActiveAt": 1,
               "projectId": proj.id, "isActive": True}
        rec.update(lineage)
        s._write_json(s._chat_file(cid), rec)

    mk("root")
    # Two children the root spawned.
    mk("A", lineageRootId="root", spawnedBy="root", lineageKind="fork")
    mk("B", lineageRootId="root", spawnedBy="root", lineageKind="fork")
    s.mk, s.project_id = mk, proj.id
    yield s
    ctx._request_project_root.reset(token)


def _create(cid, content, status="active"):
    from app.mcp.tools.bead_tools import BeadCreateTool
    return asyncio.run(BeadCreateTool().execute(content=content, status=status, conversation_id=cid))


def _complete(cid, bead_id=None):
    from app.mcp.tools.bead_tools import BeadCompleteTool
    kw = {"bead_id": bead_id} if bead_id else {}
    return asyncio.run(BeadCompleteTool().execute(conversation_id=cid, **kw))


def _status(cid):
    from app.mcp.tools.bead_tools import BeadStatusTool
    return asyncio.run(BeadStatusTool().execute(conversation_id=cid))["tree"]


def _beads(s):
    return {b["content"]: b for b in s._read_json(s._chat_file("root")).get("_beads") or []}


# ── the tools ─────────────────────────────────────────────────────────────

def test_no_argument_complete_does_not_close_another_conversations_bead(tree):
    assert _create("A", "A's task")["ok"] is True
    bead = _beads(tree)["A's task"]
    assert bead["owner_conversation_id"] == "A"
    r = _complete("B")
    assert _beads(tree)["A's task"]["status"] == "active", f"B closed A's bead: {r}"
    # B is told which bead that is, so it can still name it.
    assert r.get("ok") is False and bead["id"] in r["message"]
    # The owner's own no-argument completion closes it.
    r = _complete("A")
    assert r.get("ok") is True and r["completed"] == bead["id"]
    assert _beads(tree)["A's task"]["status"] == "completed"


def test_creating_an_active_bead_does_not_park_another_conversations_bead(tree):
    assert _create("A", "A's task")["ok"] is True
    assert _create("B", "B's task")["ok"] is True
    b = _beads(tree)
    assert b["A's task"]["status"] == "active", "B's bead_create parked A's active bead"
    assert b["B's task"]["status"] == "active"
    assert b["B's task"]["parent_id"] is None, "B's bead was hung under A's thread"
    r = _complete("B")
    assert r["ok"] is True and r["resumed"] is None      # A's bead is not B's to resume into
    b = _beads(tree)
    assert b["B's task"]["status"] == "completed" and b["A's task"]["status"] == "active"


def test_another_conversations_bead_is_closed_by_id_and_one_conversation_is_unchanged(tree):
    assert _create("A", "A's task")["ok"] is True
    bead_id = _beads(tree)["A's task"]["id"]
    assert _complete("B", bead_id=bead_id)["ok"] is True
    assert _beads(tree)["A's task"]["status"] == "completed"
    # One conversation on its own: a second active bead parks the first,
    # completing it resumes the first.
    assert _create("root", "first")["ok"] is True
    assert _create("root", "second")["ok"] is True
    assert _beads(tree)["first"]["status"] == "parked"
    assert _beads(tree)["second"]["parent_id"] == _beads(tree)["first"]["id"]
    r = _complete("root")
    assert r["ok"] is True and r["resumed"] == _beads(tree)["first"]["id"]
    b = _beads(tree)
    assert b["second"]["status"] == "completed" and b["first"]["status"] == "active"


def test_a_handoff_continuation_answers_for_the_segment_it_continues(tree):
    assert _create("A", "A's task")["ok"] is True
    # A2 continues A (a continuation of a spawned child keeps spawnedBy).
    tree.mk("A2", lineageRootId="root", branchedFrom="A", lineageKind="handoff", spawnedBy="root")
    # D is a child A spawned from a handoff document: same lineage fields,
    # but it is A's child, not A's continuation.
    tree.mk("D", lineageRootId="root", branchedFrom="A", lineageKind="handoff", spawnedBy="A")
    from app.storage.beads import owner_ids
    assert owner_ids("A2") == {"A2", "A"} and owner_ids("D") == {"D"}
    assert _complete("D").get("ok") is False
    assert _beads(tree)["A's task"]["status"] == "active"
    assert _create("A2", "next step")["ok"] is True      # hangs under A's thread and parks it
    b = _beads(tree)
    assert b["next step"]["parent_id"] == b["A's task"]["id"] and b["A's task"]["status"] == "parked"
    assert _complete("A2")["resumed"] == b["A's task"]["id"]
    assert _complete("A2")["ok"] is True
    assert _beads(tree)["A's task"]["status"] == "completed"


def test_a_bead_with_no_owner_is_anyones(tree):
    """Beads written before the field existed, and trees one conversation uses."""
    from app.storage.beads import load_bead_tree, save_bead_tree
    t = load_bead_tree(chat_storage=tree, conversation_id="root")
    t.beads.append(Bead(content="old thread", status="active"))
    save_bead_tree(t, chat_storage=tree, conversation_id="root")
    assert _beads(tree)["old thread"]["owner_conversation_id"] is None
    assert _complete("B")["ok"] is True
    assert _beads(tree)["old thread"]["status"] == "completed"


def test_status_and_prompt_show_each_conversation_its_own_thread(tree, monkeypatch):
    assert _create("A", "A is doing this")["ok"] is True
    assert _create("A", "set aside", status="parked")["ok"] is True
    mine, theirs = _status("A"), _status("B")
    assert "ACTIVE PATH" in mine and "A is doing this" in mine.split("PARKED")[0]
    assert "ACTIVE PATH" not in theirs
    assert "OTHER CONVERSATIONS" in theirs and "A is doing this" in theirs.split("OTHER CONVERSATIONS")[1]
    assert "set aside" in theirs                         # the parked list is the tree's

    from app.utils import bead_prompt
    monkeypatch.setattr("app.mcp.builtin_tools.is_builtin_category_enabled", lambda c: True)
    monkeypatch.setattr(bead_prompt, "_is_global_ephemeral", lambda: False)
    for_a = bead_prompt.get_bead_status_summary(turn_count=5, conversation_id="A")
    for_b = bead_prompt.get_bead_status_summary(turn_count=5, conversation_id="B")
    assert "Currently working on: A is doing this" in for_a
    assert "set aside" in for_b and "Currently working on" not in for_b


# ── the API the bead chip uses ────────────────────────────────────────────

def test_api_reports_and_resumes_per_conversation(tree):
    from app.api.beads import ResumeBeadRequest, get_beads, resume_bead
    assert _create("A", "A's task")["ok"] is True
    assert _create("A", "later", status="parked")["ok"] is True
    b = _beads(tree)
    assert get_beads(tree.project_id, "A", None)["active_id"] == b["A's task"]["id"]
    assert get_beads(tree.project_id, "B", None)["active_id"] is None
    # B takes up the parked thread: A's active bead is left alone.
    r = resume_bead(tree.project_id, "B", ResumeBeadRequest(bead_id=b["later"]["id"]), None)
    assert r["ok"] is True
    b = _beads(tree)
    assert b["later"]["status"] == "active" and b["later"]["owner_conversation_id"] == "B"
    assert b["A's task"]["status"] == "active"
    assert get_beads(tree.project_id, "B", None)["active_id"] == b["later"]["id"]


# ── two writers ───────────────────────────────────────────────────────────

def test_interleaved_writers_keep_each_others_beads(tree):
    from app.storage.beads import load_bead_tree, save_bead_tree
    ta = load_bead_tree(chat_storage=tree, conversation_id="A")           # A reads
    tb = load_bead_tree(chat_storage=tree, conversation_id="B")           # B reads
    tb.beads.append(Bead(content="B's thread", status="parked"))
    save_bead_tree(tb, chat_storage=tree, conversation_id="B")            # B writes
    ta.beads.append(Bead(content="A's thread", status="parked"))
    save_bead_tree(ta, chat_storage=tree, conversation_id="A")            # A writes what it read, plus one
    assert sorted(_beads(tree)) == ["A's thread", "B's thread"]

    # A status change by one writer survives a later write by another whose
    # copy still shows the old status.
    ta = load_bead_tree(chat_storage=tree, conversation_id="A")
    tb = load_bead_tree(chat_storage=tree, conversation_id="B")
    next(b for b in tb.beads if b.content == "A's thread").status = "completed"
    save_bead_tree(tb, chat_storage=tree, conversation_id="B")
    ta.beads.append(Bead(content="a third", status="parked"))
    save_bead_tree(ta, chat_storage=tree, conversation_id="A")
    b = _beads(tree)
    assert sorted(b) == ["A's thread", "B's thread", "a third"]
    assert b["A's thread"]["status"] == "completed"


def test_a_tree_built_by_hand_still_replaces_the_list(tree):
    """Control for the merge: only a tree that was loaded knows what its
    caller changed.  One assembled from scratch is written as given."""
    from app.storage.beads import load_bead_tree, save_bead_tree
    t = load_bead_tree(chat_storage=tree, conversation_id="root")
    t.beads.append(Bead(content="kept?", status="parked"))
    save_bead_tree(t, chat_storage=tree, conversation_id="root")
    save_bead_tree(BeadTree(beads=[Bead(content="only this", status="parked")]),
                   chat_storage=tree, conversation_id="root")
    assert sorted(_beads(tree)) == ["only this"]


# ── model and branch ──────────────────────────────────────────────────────

def test_active_bead_for():
    t = BeadTree(beads=[
        Bead(id="a", content="a", status="active", owner_conversation_id="A", created_at=1),
        Bead(id="u", content="u", status="active", created_at=2),
        Bead(id="b", content="b", status="active", owner_conversation_id="B", created_at=3),
    ])
    assert t.active_bead_for({"A"}).id == "u"            # newest of its own and the unowned
    assert t.active_bead_for({"B"}).id == "b"
    assert t.active_bead_for(frozenset()).id == "b"      # no conversation: the tree-wide one
    assert [x.id for x in t.active_beads_of_others({"A"})] == ["b"]
    assert t.active_beads_of_others(frozenset()) == []


def test_a_branch_owns_the_beads_it_inherits():
    from app.storage.beads import inherit_beads_for_seam
    src = BeadTree(beads=[Bead(id="x", content="x", status="parked", message_index=2,
                               owner_conversation_id="A")])
    _seam, inherited, _label = inherit_beads_for_seam(src, "x", "A")
    assert inherited[0].status == "active" and inherited[0].owner_conversation_id is None
    assert src.beads[0].owner_conversation_id == "A"     # the source is not touched
