"""A scheduled fire the infrastructure held before it started runs when the
infrastructure is back.

``held`` is a terminal run status and the only code that continued a held
run was an HTTP endpoint a person calls, so a nightly held at 03:00 on an
expired credential stayed held: on this machine 94 scheduled runs were held
on ``authentication_error``, 87 of them by the launch preflight before any
block ran, and none was ever continued.

Seam: the scheduler tick (``_tick_card``) with the real run driver, run
storage and schedule state.  Only the credential check and the block
executor are stubbed.
"""
import asyncio
import time
from unittest.mock import patch

import pytest

from app.agents import task_scheduler as ts
from app.models.project import ProjectCreate
from app.models.task_card import Artifact, Block, TaskCardCreate
from app.models.task_run import TaskRunBlockState, TaskRunCreate
from app.storage.projects import ProjectStorage
from app.storage.task_cards import TaskCardStorage
from app.storage.task_runs import TaskRunStorage
from app.utils.paths import get_project_dir, get_ziya_home

HOUR_MS = 3_600_000


@pytest.fixture
def env(tmp_path, monkeypatch):
    monkeypatch.setenv("ZIYA_HOME", str(tmp_path))
    monkeypatch.delenv("ZIYA_SKIP_LAUNCH_PREFLIGHT", raising=False)
    from app.utils import credential_preflight as cp
    cp.reset_for_tests()
    getattr(ts, "_held_memo", {}).clear()
    repo = tmp_path / "repo"
    repo.mkdir()
    project = ProjectStorage(get_ziya_home()).create(ProjectCreate(path=str(repo), name="repo"))
    body = [Block(block_type="group", id="g1", name="steps", body=[
        Block(block_type="task", id="t1", name="one", instructions="x"),
        Block(block_type="task", id="t2", name="two", instructions="y")])]
    sched = Block(block_type="schedule", id="s1", name="nightly", schedule_mode="interval",
                  schedule_interval_value=1, schedule_interval_unit="hours", body=body)
    card = TaskCardStorage(get_project_dir(project.id)).create(
        TaskCardCreate(name="nightly", description="", root=sched))
    target = ts._ScheduledCard(project_id=project.id, card_id=card.id, card_name=card.name,
                               block=card.root, body_root=ts._resolve_body_root(card.root))
    return target, TaskRunStorage(get_project_dir(project.id))


class Cred:
    """The credential check.  ``launch_ok`` is what the run driver's forced
    launch preflight sees; ``ok`` is what everything else sees."""
    ok = False
    launch_ok = None

    async def check(self, endpoint=None, **kw):
        ok = self.ok if (self.launch_ok is None or not kw.get("force")) else self.launch_ok
        return (True, "") if ok else (False, "Midway session expired")


async def _settle(n=80):
    for _ in range(n):
        await asyncio.sleep(0)


def _runs(storage, card_id):
    return sorted(storage.list(card_id=card_id), key=lambda r: (r.attempt or 1, r.created_at or 0))


def _patches(cred, fake_exec):
    return (patch("app.utils.credential_preflight.check_endpoint_async", side_effect=cred.check),
            patch("app.utils.credential_preflight.current_endpoint", return_value="bedrock"),
            patch("app.agents.block_executor.execute_block", side_effect=fake_exec))


def _ticker(target, cred, executed):
    async def fake_exec(block, ctx):
        executed.append(ctx.run_id)
        return Artifact(summary="ok")

    async def tick(now_ms):
        p1, p2, p3 = _patches(cred, fake_exec)
        with p1, p2, p3:
            await ts._tick_card(target, now_ms)
            await _settle()
    return tick


def _state(target):
    return ts._read_state(target.project_id)[target.card_id]


def test_a_fire_held_on_an_expired_credential_runs_when_the_credential_returns(env):
    target, storage = env
    cred, executed = Cred(), []
    tick = _ticker(target, cred, executed)

    async def go():
        now = int(time.time() * 1000)
        ts._write_state(target.project_id, {target.card_id: {
            "block_id": "s1", "fires_so_far": 0, "last_fire_at": None,
            "next_fire_at": now - 1000, "run_ids": []}})
        await tick(now)                                   # 03:00, credential expired
        first = _runs(storage, target.card_id)
        assert len(first) == 1 and first[0].status == "held"       # control: the hold happened
        assert first[0].held_reason == "authentication_error" and executed == []
        slot = _state(target)["next_fire_at"]
        assert slot > now + 10 * 60_000                   # the next slot is an hour away
        await tick(now + 200_000)                         # still expired: nothing to do
        assert len(_runs(storage, target.card_id)) == 1
        cred.ok = True                                    # the person signs in again
        await tick(now + 215_000)                         # the slot is NOT due
        runs = _runs(storage, target.card_id)
        assert len(runs) == 2, "the held fire was never continued; the night's work is lost"
        again = runs[1]
        assert again.parent_run_id == first[0].id and again.root_run_id == first[0].id
        assert again.attempt == 2 and again.resume_kind == "rerun"
        assert again.launch_context == "headless"
        assert again.status == "done" and executed == [again.id]
        await tick(now + 230_000)                         # continued once, not on every tick
        await tick(slot - 1)                              # up to the next slot: nothing more
        rec = _state(target)
        assert len([r for r in _runs(storage, target.card_id) if r.parent_run_id]) == 1
        assert rec["fires_so_far"] == 1, "a continuation is not a new fire"
        assert rec["resumes_so_far"] == 1 and rec["run_ids"][:2] == [again.id, first[0].id]
    asyncio.run(go())


def _held(target, storage, *, reason="authentication_error", launch_context="headless",
          attempt=1, held_s_ago=200, started=False, next_fire_in_ms=HOUR_MS):
    now = int(time.time() * 1000)
    run = storage.create(TaskRunCreate(card_id=target.card_id, source_conversation_id=None,
                                       launch_context=launch_context, attempt=attempt))
    for bid in ("g1", "t1", "t2"):
        storage.set_block_state(run.id, TaskRunBlockState(
            block_id=bid, block_type="group" if bid == "g1" else "task", status="queued"))
    if started:
        storage.set_block_state(run.id, TaskRunBlockState(
            block_id="t1", block_type="task", status="done", artifact=Artifact(summary="one done")))
    storage.mark_held(run.id, reason=reason, block_id="g1", error="x")
    rec = storage.get(run.id)
    rec.completed_at = now - held_s_ago * 1000
    storage._write_json(storage._run_file(run.id), rec.model_dump())
    ts._write_state(target.project_id, {target.card_id: {
        "block_id": "s1", "fires_so_far": 1, "last_fire_at": 1,
        "next_fire_at": now + next_fire_in_ms, "run_ids": [run.id]}})
    return run, now


def _hand_continued(target, storage, run):
    child = storage.create(TaskRunCreate(card_id=target.card_id, parent_run_id=run.id,
                                         root_run_id=run.id, attempt=2))
    storage.update_status(child.id, "done")


def _another_live_run(target, storage, run):
    storage.create(TaskRunCreate(card_id=target.card_id))     # queued: a person is running the card


LEFT_ALONE = {
    "a run the user stopped": dict(reason="user_abort"),
    "a hand-launched run": dict(launch_context="interactive"),
    # Part-way with a card snapshot is resumed: test_scheduler_held_part_way_resume.py
    "a run held part-way with no card snapshot": dict(started=True, reason="server_restart"),
    "a hold older than a day": dict(held_s_ago=25 * 3600),
    "a fire already continued three times": dict(attempt=4),
    "a hold from a moment ago": dict(held_s_ago=30),
    "a fire whose next slot is due": dict(next_fire_in_ms=-1000),
    "a run a person already continued": dict(after=_hand_continued),
    "a card someone is running now": dict(after=_another_live_run),
}


@pytest.mark.parametrize("case", sorted(LEFT_ALONE))
def test_these_holds_are_left_for_a_person(env, case):
    target, storage = env
    cred, executed = Cred(), []
    cred.ok = True
    kwargs = dict(LEFT_ALONE[case])
    after = kwargs.pop("after", None)
    run, now = _held(target, storage, **kwargs)
    if after:
        after(target, storage, run)
    before = {r.id for r in storage.list(card_id=target.card_id)}
    asyncio.run(_ticker(target, cred, executed)(now))
    new = [r for r in storage.list(card_id=target.card_id) if r.id not in before]
    assert not [r for r in new if r.parent_run_id == run.id], case
    assert storage.get(run.id).status == "held"


INFRASTRUCTURE_HOLDS = ("authentication_error", "server_restart", "connection_error",
                        "throttling_error", "transient_service_error")


@pytest.mark.parametrize("reason", INFRASTRUCTURE_HOLDS)
def test_control_an_infrastructure_hold_before_any_block_ran_is_continued(env, reason):
    target, storage = env
    assert set(INFRASTRUCTURE_HOLDS) == set(ts.RESUMABLE_HOLDS)
    cred, executed = Cred(), []
    cred.ok = True
    run, now = _held(target, storage, reason=reason)
    asyncio.run(_ticker(target, cred, executed)(now))
    assert len(executed) == 1
    assert storage.get(executed[0]).parent_run_id == run.id


def test_a_fire_is_continued_at_most_three_times_with_growing_waits(env):
    target, storage = env
    cred, executed = Cred(), []
    cred.ok, cred.launch_ok = True, False        # the check passes, the launch still cannot sign in
    tick = _ticker(target, cred, executed)
    run, now = _held(target, storage, held_s_ago=0, next_fire_in_ms=2 * HOUR_MS)

    async def go():
        seen = []
        for at_s in (60, 130, 300, 620, 1000, 1810, 3000, 5000):
            await tick(now + at_s * 1000)
            seen.append(len(_runs(storage, target.card_id)))
        return seen
    seen = asyncio.run(go())
    #        60 130 300 620 1000 1810 3000 5000   seconds after the first hold
    assert seen == [1, 2, 2, 3, 3, 4, 4, 4], seen
    runs = _runs(storage, target.card_id)
    assert [r.attempt for r in runs] == [1, 2, 3, 4]
    assert {r.status for r in runs} == {"held"} and executed == []
    assert {r.root_run_id or r.id for r in runs} == {run.id}
    assert _state(target)["resumes_so_far"] == 3 and _state(target)["fires_so_far"] == 1


def test_a_finished_newest_run_is_read_once_not_on_every_tick(env, monkeypatch):
    target, storage = env
    cred, executed = Cred(), []
    cred.ok = True
    run, now = _held(target, storage, reason="user_abort")
    reads = []
    real_get = TaskRunStorage.get
    monkeypatch.setattr(TaskRunStorage, "get",
                        lambda self, run_id: reads.append(run_id) or real_get(self, run_id))
    tick = _ticker(target, cred, executed)

    async def go():
        for i in range(4):
            await tick(now + i * 15_000)
    asyncio.run(go())
    assert reads == [run.id]
