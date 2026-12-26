"""Deleting a conversation deletes every conversation spawned under it
(``delete_tree`` / ``delete_branch`` in app/utils/spawn_supervisor.py, the
conversation DELETE endpoint in app/api/chats.py).

Reported 2026-12-08: deleting a parent left its children behind.  The
sidebar delete removed one record; the wait line's Delete removed only the
children this server held in a tree or that were running.  The rest stayed
on disk with a ``branchedFrom`` that pointed at nothing, and the sidebar
drew them at the top level.

Real records under a temp ZIYA_HOME.  The descendants are found from the
records (``spawnedBy``), so most cases here hold nothing in memory: that
is the state after a restart, and the one that was broken.
"""
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.models.chat import ChatCreate
from app.storage.chats import ChatStorage
from app.utils import chat_spawn as sp
from app.utils import spawn_join as sj
from app.utils import spawn_supervisor as sup
from app.utils.paths import get_project_dir

from tests.test_chat_spawn import ITEMS  # noqa: F401
from tests.test_server_turn import B, _disk, _write, env  # noqa: F401 -- env is a fixture
from tests.test_spawn_supervisor import _tree


@pytest.fixture(autouse=True)
def _clean(monkeypatch):
    monkeypatch.delenv("ZIYA_SPAWN_SUPERVISOR", raising=False)
    sp._reset_for_tests()
    yield
    sp._reset_for_tests()


def _storage():
    return ChatStorage(get_project_dir(B))


def _record(title, **fields):
    """A conversation record with no trace in this process's memory."""
    cid = _storage().create(ChatCreate(title=title)).id
    raw = _disk(B, cid)
    raw.update(fields)
    _write(B, cid, raw)
    return cid


def _spawned(title, parent):
    return _record(title, spawnedBy=parent, branchedFrom=parent, lineageKind="fork")


def _exists(cid):
    return _storage()._chat_file(cid).exists()


def _family(parent):
    """parent -> (a -> a1 -> a2), b; plus a fork of the parent and a
    stranger, neither spawned by anything."""
    a, b = _spawned("a", parent), _spawned("b", parent)
    a1 = _spawned("a1", a)
    a2 = _spawned("a2", a1)
    fork = _record("fork", branchedFrom=parent, lineageKind="fork")
    stranger = _record("stranger")
    return [a, b, a1, a2], [fork, stranger]


# ── delete_tree: the records decide ───────────────────────────────────────

async def test_every_spawned_descendant_goes_with_the_parent(env):
    _src, parent = env
    spawned, kept = _family(parent)
    assert all(_exists(c) for c in [parent] + spawned + kept)

    deleted = await sup.delete_tree(parent, _storage())

    assert deleted[0] == parent and set(deleted) == {parent, *spawned}
    assert not any(_exists(c) for c in [parent] + spawned)
    # Not spawned by it: a fork the user made, an unrelated conversation.
    assert all(_exists(c) for c in kept)


async def test_deleting_a_child_takes_its_own_children_only(env):
    _src, parent = env
    (a, b, a1, a2), kept = _family(parent)

    deleted = await sup.delete_tree(a, _storage())

    assert set(deleted) == {a, a1, a2}
    assert not any(_exists(c) for c in (a, a1, a2))
    assert all(_exists(c) for c in [parent, b] + kept)


async def test_a_handed_off_segment_is_deleted_alone(env):
    """Its children report to the continuation now."""
    _src, parent = env
    child = _spawned("child", parent)
    nxt = _record("continuation", branchedFrom=parent, lineageKind="handoff")
    raw = _disk(B, parent)
    raw["handedOffTo"] = nxt
    _write(B, parent, raw)

    assert await sup.delete_tree(parent, _storage()) == [parent]
    assert not _exists(parent) and _exists(child) and _exists(nxt)


async def test_a_handoff_to_a_deleted_conversation_does_not_shield_the_children(env):
    _src, parent = env
    child = _spawned("child", parent)
    raw = _disk(B, parent)
    raw["handedOffTo"] = "no-such-conversation"
    _write(B, parent, raw)

    assert set(await sup.delete_tree(parent, _storage())) == {parent, child}
    assert not _exists(child)


async def test_a_missing_conversation_deletes_nothing(env):
    """A second delete of the parent must not reach conversations whose
    spawnedBy still names it."""
    _src, _parent = env
    orphan = _spawned("orphan", "gone-parent")
    assert await sup.delete_tree("gone-parent", _storage()) == []
    assert _exists(orphan)


# ── a tree this server is running ─────────────────────────────────────────

async def test_deleting_the_top_of_a_running_tree_leaves_nothing_supervised(env):
    _src, parent = env
    ids = await _tree(parent)
    assert parent in sj._joins and all(_exists(c) for c in ids)   # the path ran
    finished = _spawned("finished long ago", ids[0])              # in no tree here

    deleted = await sup.delete_tree(parent, _storage())

    assert set(deleted) == {parent, *ids, finished}
    assert not any(_exists(c) for c in [parent, finished] + ids)
    assert parent not in sj._joins and parent not in sup._roots
    assert not any(c in sup._nodes() for c in [parent] + ids)
    assert not sp.spawned_children(parent)


async def test_delete_branch_takes_children_the_server_does_not_hold(env):
    """The wait line's Delete on a row: a finished grandchild known only
    from its record was left behind."""
    _src, parent = env
    one, two = await _tree(parent)
    grandchild = _spawned("finished long ago", one)
    great = _spawned("and its child", grandchild)

    res = await sup.delete_branch(one, caller="user")

    assert set(res["deleted"]) == {one, grandchild, great}
    assert not any(_exists(c) for c in (one, grandchild, great))
    assert _exists(parent) and _exists(two)


# ── the endpoint the sidebar calls ────────────────────────────────────────

def test_the_delete_endpoint_cascades(env):
    from app.api.chats import router
    _src, parent = env
    spawned, kept = _family(parent)
    app = FastAPI()
    app.include_router(router)
    tc = TestClient(app)

    resp = tc.delete(f"/api/v1/projects/{B}/chats/{parent}")

    assert resp.status_code == 200
    assert set(resp.json()["deletedIds"]) == {parent, *spawned}
    assert not any(_exists(c) for c in [parent] + spawned)
    assert all(_exists(c) for c in kept)
    assert tc.delete(f"/api/v1/projects/{B}/chats/{parent}").status_code == 404


# ── a deleted conversation's managed jobs are killed ──────────────────────

def test_the_delete_endpoint_kills_the_jobs_of_what_it_deletes(env, tmp_path, monkeypatch):
    """design/job-runner.md, Ownership: "Conversation deleted: its jobs
    killed".  Nothing did (2026-12-24): greps started by conversations that
    were gone ran until they finished or hit the 6 h cap."""
    import time
    import app.jobs.manager as mgr_mod
    import app.jobs.policy as pol_mod
    from app.api.chats import router
    from app.context import set_project_root
    _src, parent = env
    child = _spawned("lane", parent)
    stranger = _record("stranger")
    root = tmp_path / "jobroot"
    root.mkdir()
    monkeypatch.setenv("ZIYA_USER_CODEBASE_DIR", str(root))
    set_project_root(str(root))
    mgr_mod._MANAGER = None
    pol_mod._POLICY = pol_mod._ShellPolicy()
    m = mgr_mod.get_job_manager()
    jobs = {cid: m.start("sleep 300", project_root=str(root), conversation_id=cid,
                         owner={"conversation_id": cid})["job_id"]
            for cid in (parent, child, stranger)}
    try:
        time.sleep(0.5)
        state = lambda cid: m.get(jobs[cid]).state()["state"]  # noqa: E731
        assert all(state(c) == "running" for c in jobs)    # positive control
        app = FastAPI()
        app.include_router(router)

        resp = TestClient(app).delete(f"/api/v1/projects/{B}/chats/{parent}")

        assert resp.status_code == 200
        assert state(parent) != "running" and state(child) != "running"
        assert m.get(jobs[parent]).state().get("reason") in ("killed", "conversation_deleted")
        assert state(stranger) == "running"
    finally:
        for jid in jobs.values():
            m.kill(jid)
        mgr_mod._MANAGER = None
