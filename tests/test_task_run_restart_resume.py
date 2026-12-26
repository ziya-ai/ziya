"""A Task Card run the server's restart held is resumed when the server is
back, at the block it stopped in.

Reported 2026-12-24: after a restart the supervisor carried a tree of
spawned conversations on, and the Task Card runs those conversations had
launched (``task_card_launch``) all read "Run did not survive a server
restart".  Only a person, or the scheduler for its own headless fires,
continued a held run; a run a model launched is stamped ``interactive`` and
has nobody at its tile.

Seam: the reconciler's held record -> ``task_run_restart_resume.start`` ->
the real resume plan, launch helper, run driver, run storage and binding
storage.  Only the credential check and the block executor are stubbed.
"""
import asyncio
import inspect
import time
from unittest.mock import patch

import pytest

from app.agents import task_run_restart_resume as rr
from app.models.project import ProjectCreate
from app.models.task_card import Artifact, Block, TaskCardCreate
from app.models.task_run import TaskRunBlockState, TaskRunCreate
from app.storage.projects import ProjectStorage
from app.storage.task_bindings import TaskBindingStorage
from app.storage.task_cards import TaskCardStorage
from app.storage.task_runs import TaskRunStorage
from app.utils.paths import get_project_dir, get_ziya_home

CHAT = "chat-great-grandchild"


@pytest.fixture
def env(tmp_path, monkeypatch):
    monkeypatch.setenv("ZIYA_HOME", str(tmp_path))
    monkeypatch.setenv("ZIYA_ENABLE_MCP", "0")
    monkeypatch.delenv("ZIYA_RESUME_RUNS_AFTER_RESTART", raising=False)
    from app.utils import credential_preflight as cp
    cp.reset_for_tests()
    rr.reset_for_tests()
    monkeypatch.setattr(rr, "RETRY_S", 0.0)
    monkeypatch.setattr(rr, "MCP_WAIT_S", 0.0)
    repo = tmp_path / "repo"
    repo.mkdir()
    project = ProjectStorage(get_ziya_home()).create(ProjectCreate(path=str(repo), name="repo"))
    root = Block(block_type="group", id="g1", name="steps", body=[
        Block(block_type="task", id="t1", name="one", instructions="x"),
        Block(block_type="task", id="t2", name="two", instructions="y")])
    card = TaskCardStorage(get_project_dir(project.id)).create(
        TaskCardCreate(name="sweep", description="", root=root))
    yield project.id, card, TaskRunStorage(get_project_dir(project.id))
    rr.reset_for_tests()


def _stranded(storage, card, *, status="running", launch_context="interactive", chat=CHAT,
              parent=None, attempt=1):
    """A run as the dead server left it: t1 done, t2 in flight."""
    run = storage.create(TaskRunCreate(
        card_id=card.id, source_conversation_id=chat, launch_context=launch_context,
        parent_run_id=parent, attempt=attempt))
    storage.set_card_snapshot(run.id, {"name": card.name, "description": "", "version": 1,
                                       "root": card.root.model_dump()})
    storage.update_status(run.id, "running")
    if status != "running":
        storage.update_status(run.id, status)
    t0 = time.time() - 30
    storage.set_block_state(run.id, TaskRunBlockState(
        block_id="g1", block_type="group", status="running", started_at=t0))
    storage.set_block_state(run.id, TaskRunBlockState(
        block_id="t1", block_type="task", status="done", started_at=t0, completed_at=t0 + 1,
        artifact=Artifact(summary="one done")))
    storage.set_block_state(run.id, TaskRunBlockState(
        block_id="t2", block_type="task", status="running", started_at=t0 + 2))
    return storage.get(run.id)


def _entry(project_id, run, was="running"):
    return {"run_id": run.id, "project_id": project_id, "was": was,
            "last_active_ms": int(time.time() * 1000)}


class Cred:
    ok = True

    async def check(self, endpoint=None, **kw):
        return (True, "") if self.ok else (False, "Midway session expired")


def _go(entries, cred, seen, during=None):
    """start(entries) under the stubs; returns when the resumer and the
    runs it launched have finished."""
    async def fake_exec(block, ctx):
        seen.append(ctx)
        return Artifact(summary="resumed")

    async def go():
        with patch("app.utils.credential_preflight.check_endpoint_async", side_effect=cred.check), \
                patch("app.utils.credential_preflight.current_endpoint", return_value="bedrock"), \
                patch("app.api.task_cards.execute_block", side_effect=fake_exec):
            task = rr.start(entries)
            if during is not None:
                await during()
            if task is not None:
                await asyncio.wait_for(task, 10)
            for _ in range(200):
                await asyncio.sleep(0)
            return task
    return asyncio.run(go())


def _children(storage, card, run):
    return [r for r in storage.list(card_id=card.id) if r.parent_run_id == run.id]


def test_a_run_held_by_the_restart_is_resumed_at_the_block_it_stopped_in(env):
    pid, card, storage = env
    run = _stranded(storage, card)
    TaskBindingStorage(get_project_dir(pid)).create(CHAT, card.id, run_id=run.id,
                                                    anchor_message_id="msg-7")
    assert storage.reconcile_stale_runs() == 1
    held = storage.get(run.id)
    assert (held.status, held.held_reason, held.held_at_block_id) == ("held", "server_restart", "t2")

    seen = []
    assert _go([_entry(pid, run)], Cred(), seen) is not None
    (new,) = _children(storage, card, run)
    assert (new.attempt, new.resume_kind, new.resumed_from_block_id) == (2, "retry_from", "t2")
    assert new.root_run_id == run.id and new.source_conversation_id == CHAT
    assert new.status == "done"
    (ctx,) = seen                                             # launched once
    assert ctx.run_id == new.id and ctx.resume_from_block_id == "t2"
    assert ctx.resume_artifacts["t1"].summary == "one done"   # t1 replays, is not run again
    # The conversation that launched the held run can see the new one.
    bound = {b.run_id: b.anchor_message_id
             for b in TaskBindingStorage(get_project_dir(pid)).list_for_chat(CHAT)}
    assert bound == {run.id: "msg-7", new.id: "msg-7"}
    assert storage.get(run.id).status == "held"               # the held run is the record
    assert not rr.is_pending(run.id)


def test_the_reconciler_reports_what_the_restart_held(env):
    """The seam between the sweep and the resumer (app/storage/task_runs.py)."""
    pid, card, storage = env
    run = _stranded(storage, card)
    paused = _stranded(storage, card, status="paused")
    before = storage.get(run.id).updated_at
    held: list = []
    assert storage.reconcile_stale_runs(held) == 2
    by_id = {h["run_id"]: h for h in held}
    assert by_id[run.id] == {"run_id": run.id, "was": "running", "last_active_ms": before}
    assert by_id[paused.id]["was"] == "paused"


def test_server_start_hands_the_held_runs_to_the_resumer():
    import app.server as server
    src = inspect.getsource(server)
    assert "storage.reconcile_stale_runs(_held)" in src
    assert "task_run_restart_resume.start(_restart_held)" in src


@pytest.mark.parametrize("why", ["paused", "headless", "continued", "gone_stale", "switched_off"])
def test_runs_that_are_left_for_a_person(env, why, monkeypatch):
    pid, card, storage = env
    run = _stranded(storage, card, status="paused" if why == "paused" else "running",
                    launch_context="headless" if why == "headless" else "interactive")
    storage.reconcile_stale_runs()
    entry = _entry(pid, run, was="paused" if why == "paused" else "running")
    if why == "continued":
        storage.create(TaskRunCreate(card_id=card.id, parent_run_id=run.id, attempt=2))
    if why == "gone_stale":
        entry["last_active_ms"] -= int((rr.RESUME_WINDOW_S + 60) * 1000)
    if why == "switched_off":
        monkeypatch.setenv("ZIYA_RESUME_RUNS_AFTER_RESTART", "0")
    seen = []
    _go([entry], Cred(), seen)
    assert seen == []
    assert len(_children(storage, card, run)) == (1 if why == "continued" else 0)
    assert storage.get(run.id).status == "held"


def test_a_run_that_keeps_dying_with_the_server_is_not_started_a_fourth_time(env):
    pid, card, storage = env

    def chain(n):
        prev = None
        for attempt in range(1, n + 1):
            r = _stranded(storage, card, parent=prev, attempt=attempt)
            storage.reconcile_stale_runs()
            prev = r.id
        return r

    # Control: a restart ended it one time fewer, and it is resumed.
    short, seen = chain(rr.MAX_RESTART_RESUMES - 1), []
    _go([_entry(pid, short)], Cred(), seen)
    (ctx,) = seen
    assert [r.id for r in _children(storage, card, short)] == [ctx.run_id]

    last, seen = chain(rr.MAX_RESTART_RESUMES), []
    _go([_entry(pid, last)], Cred(), seen)
    assert seen == [] and _children(storage, card, last) == []
    assert storage.get(last.id).status == "held"


def test_nothing_is_launched_until_the_credential_checks_out(env):
    """A run launched into a dead endpoint is held by the preflight before
    any block runs, and resuming THAT run replays nothing."""
    pid, card, storage = env
    run = _stranded(storage, card)
    storage.reconcile_stale_runs()
    cred, seen, during_seen = Cred(), [], {}
    cred.ok = False

    async def during():
        for _ in range(50):
            await asyncio.sleep(0)
        during_seen["pending"] = rr.is_pending(run.id)
        during_seen["children"] = len(_children(storage, card, run))
        cred.ok = True                                        # the person signs in

    _go([_entry(pid, run)], cred, seen, during)
    assert during_seen == {"pending": True, "children": 0}
    (new,) = _children(storage, card, run)
    assert new.status == "done" and len(seen) == 1
    assert new.held_reason is None


def test_the_supervisor_counts_a_run_being_resumed_as_work_in_progress(env, monkeypatch):
    """Otherwise the launching conversation is told its run 'ended held' in
    the moments, or the credential outage, before the resume."""
    from app.utils import chat_spawn, spawn_supervisor as sup
    pid, card, storage = env
    run = _stranded(storage, card)
    TaskBindingStorage(get_project_dir(pid)).create(CHAT, card.id, run_id=run.id)
    storage.reconcile_stale_runs()
    monkeypatch.setattr(chat_spawn, "_load", lambda cid: (pid, {}))

    def task_runs():
        return [(w["id"], w["live"], w["result"]) for w in sup._work_sync(CHAT)
                if w["kind"] == "task run"]

    assert task_runs() == [(run.id, False, "ended held")]     # control: not pending
    rr._pending[run.id] = _entry(pid, run)
    assert task_runs() == [(run.id, True, "held by the server restart; being resumed")]
