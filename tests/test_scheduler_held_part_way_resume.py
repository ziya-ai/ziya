"""A scheduled fire the infrastructure held part-way is resumed, with the
plan a person gets from resume-from-block.

The held-fire continuation ran again only a fire held before any block ran.
A fire held part-way (a server restart in the middle of a nightly audit, a
credential that expired at stage four) stayed held until a person resumed
it from its page: on one machine 26 scheduled runs were held that way and
none was resumed.  Running the body again from the top would repeat what
the finished blocks did, so the scheduler now asks the same planner the
resume-from-block endpoint uses (app/utils/resume_plan.py): finished blocks
replay their recorded artifacts and the block the hold names runs again.

Seam: the scheduler tick with the real run driver, run storage, schedule
state and launch helper.  Only the credential check and the block executor
are stubbed; the stub sees the ExecutionContext the plan built.
"""
import asyncio
import time
from unittest.mock import patch

import pytest

from app.agents import task_scheduler as ts
from app.agents.task_executor import TaskInfraError
from app.models.task_card import Artifact
from app.models.task_run import TaskRunBlockState
from app.utils import resume_plan

from tests.test_scheduler_held_fire_resume import Cred, _patches, _runs, _settle, env  # noqa: F401


@pytest.fixture(autouse=True)
def _no_wait(monkeypatch):
    monkeypatch.setattr(ts, "RESUME_BACKOFF_S", (0, 0, 0))


def _due(target, now):
    ts._write_state(target.project_id, {target.card_id: {
        "block_id": "s1", "fires_so_far": 0, "last_fire_at": None,
        "next_fire_at": now - 1, "run_ids": []}})


def _executor(storage, seen):
    """The first run finishes t1 and is held in t2; a resumed run succeeds."""
    async def fake_exec(block, ctx):
        seen.append(ctx)
        if not ctx.resume_from_block_id:
            storage.set_block_state(ctx.run_id, TaskRunBlockState(
                block_id="t1", block_type="task", status="done",
                artifact=Artifact(summary="one done")))
            raise TaskInfraError("server restarting", infra_kind="server_restart", block_id="t2")
        return Artifact(summary="resumed")
    return fake_exec


def _ticks(target, cred, fake_exec, now, n):
    async def go():
        p1, p2, p3 = _patches(cred, fake_exec)
        # A resume is launched by app/api/task_cards.py, whose driver looks
        # up its own module's execute_block.
        p4 = patch("app.api.task_cards.execute_block", side_effect=fake_exec)
        with p1, p2, p3, p4:
            for i in range(n):
                await ts._tick_card(target, now + i * 15_000)
                await _settle()
    asyncio.run(go())


def test_a_fire_held_part_way_resumes_at_the_block_it_was_held_at(env):
    target, storage = env
    cred, seen = Cred(), []
    cred.ok = True
    now = int(time.time() * 1000)
    _due(target, now)
    _ticks(target, cred, _executor(storage, seen), now, 8)
    first, second = _runs(storage, target.card_id)
    assert first.status == "held" and first.held_at_block_id == "t2"      # the path ran
    assert any(st.artifact for st in first.block_states.values())         # held part-way
    assert (second.parent_run_id, second.attempt, second.resume_kind) == (first.id, 2, "retry_from")
    assert second.resumed_from_block_id == "t2" and second.launch_context == "headless"
    assert second.status == "done"
    fire, resumed = seen                                                   # once, not on every tick
    assert resumed.run_id == second.id and resumed.resume_from_block_id == "t2"
    assert resumed.resume_artifacts["t1"].summary == "one done"           # t1 replays, not re-run
    assert resumed.scope_stack[:1] == fire.scope_stack[:1]                # the schedule block's scope
    rec = ts._read_state(target.project_id)[target.card_id]
    assert rec["fires_so_far"] == 1 and rec["resumes_so_far"] == 1        # a resume is not a fire
    assert rec["run_ids"][0] == second.id


def test_a_run_the_planner_cannot_resume_is_left_for_a_person_and_not_asked_again(env, monkeypatch):
    target, storage = env
    cred, seen, asked = Cred(), [], []
    cred.ok = True

    def refuse(run, store, block_id, mode="retry"):
        asked.append(block_id)
        raise resume_plan.ResumePlanError(422, "the snapshot is not loadable")
    monkeypatch.setattr(resume_plan, "plan_resume", refuse)
    now = int(time.time() * 1000)
    _due(target, now)
    _ticks(target, cred, _executor(storage, seen), now, 8)
    (only,) = _runs(storage, target.card_id)
    assert only.status == "held" and len(seen) == 1
    assert asked == ["t2"]                                                 # asked once, then left


def test_control_with_the_credential_still_invalid_nothing_is_resumed(env):
    target, storage = env
    cred, seen = Cred(), []
    cred.ok, cred.launch_ok = False, True        # the fire's own launch check passes, later checks fail
    now = int(time.time() * 1000)
    _due(target, now)
    _ticks(target, cred, _executor(storage, seen), now, 8)
    (only,) = _runs(storage, target.card_id)
    assert only.status == "held" and len(seen) == 1


def test_the_endpoint_plans_with_the_same_planner(env, monkeypatch):
    from fastapi import HTTPException
    from app.api.task_runs import resume_run_from_block
    target, storage = env
    cred, seen = Cred(), []
    cred.ok = True
    with patch.object(ts, "_resume_part_way", side_effect=AssertionError("not here")):
        now = int(time.time() * 1000)
        _due(target, now)
        _ticks(target, cred, _executor(storage, seen), now, 1)
    (held,) = _runs(storage, target.card_id)

    def planner(run, store, block_id, mode="retry"):
        raise resume_plan.ResumePlanError(418, f"planned {block_id} {mode}")
    monkeypatch.setattr(resume_plan, "plan_resume", planner)
    with pytest.raises(HTTPException) as err:
        asyncio.run(resume_run_from_block(target.project_id, held.id, "t2", mode="continue"))
    assert err.value.status_code == 418 and err.value.detail == "planned t2 continue"
