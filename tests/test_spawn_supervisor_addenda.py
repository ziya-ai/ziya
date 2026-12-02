"""Batch late posts without blocking the initial parent response."""
import copy

import pytest

from app.utils import chat_post as cp, chat_spawn as sp, spawn_join as sj, spawn_supervisor as sup
from tests.test_server_turn import env  # noqa: F401
from tests.test_spawn_supervisor import T0, _tree, _recorder, _standin
from tests.test_spawn_supervisor_credential_lapse import _finished


@pytest.fixture(autouse=True)
def clean():
    sp._reset_for_tests()
    yield
    sp._reset_for_tests()


@pytest.mark.parametrize("posts", [0, 1, 3])
@pytest.mark.parametrize("restore", [False, True])
async def test_wait_for_all_children_then_wake_once_only_with_addenda(env, posts, restore):
    _, parent = env
    one, two = await _tree(parent)
    for cid in (one, two):
        await cp.post_to_chat(cid, "parent", "initial report", "context")
    active = {one, two}
    wakes = []
    calls, poke = _recorder()

    async def wake(join, notice, final):
        wakes.append((join.parent_id, notice))
        _finished(join.parent_id)

    async def tick(dt):
        return await sup.run_pass(now=T0 + dt, active_ids=lambda: active,
                                  wake=wake, poke=poke, judge=sup.no_judge)

    assert (await tick(0))["woken"] == [parent]  # early response stays early
    for i in range(posts):
        await cp.post_to_chat(one, "parent", f"addendum {i}", "context")
    stranger = _standin()
    await cp.post_to_chat(stranger, parent, "unrelated context", "context")
    active.remove(one)
    _finished(one)
    assert (await tick(1))["woken"] == []  # sibling still running
    if restore:
        state = copy.deepcopy(sup._serialize(parent))
        sj._joins.clear()
        sup._roots.clear()
        sup._restore(state)
    active.clear()
    active.add(parent)  # never interrupt the initial response
    _finished(two)
    assert (await tick(2))["woken"] == []
    active.clear()
    out = await tick(3)
    assert out["woken"] == ([parent] if posts else [])
    assert len(wakes) == (2 if posts else 1)
    assert (await tick(4))["woken"] == []
    assert calls == []


async def test_followup_wake_retries_and_honors_the_running_cap(env, monkeypatch):
    _, parent = env
    one, two = await _tree(parent)
    for cid in (one, two):
        await cp.post_to_chat(cid, "parent", "report", "context")
    active = {one, two}
    calls, poke = _recorder()
    attempts = []

    async def wake(join, notice, final):
        attempts.append(notice)
        if len(attempts) == 2:
            raise RuntimeError("temporary wake failure")
        _finished(parent)

    async def tick(dt):
        return await sup.run_pass(now=T0 + dt, active_ids=lambda: active,
                                  wake=wake, poke=poke, judge=sup.no_judge)

    await tick(0)
    await cp.post_to_chat(one, "parent", "addendum", "context")
    active.clear()
    for cid in (one, two):
        _finished(cid)
    monkeypatch.setattr(sp, "has_slot", lambda *a: False)
    assert (await tick(1))["woken"] == [] and len(attempts) == 1
    monkeypatch.setattr(sp, "has_slot", lambda *a: True)
    assert (await tick(2))["woken"] == [] and len(attempts) == 2
    assert parent in sup._roots[parent].addenda
    assert (await tick(3))["woken"] == [] and len(attempts) == 2
    assert (await tick(63))["woken"] == [parent] and len(attempts) == 3
    assert (await tick(64))["woken"] == []


async def test_addenda_resume_the_immediate_parent_not_the_root(env):
    _, root = env
    parent, other = await _tree(root)
    one, two = await _tree(parent)
    for cid in (one, two):
        await cp.post_to_chat(cid, "parent", "report", "context")
    active = {one, two, other}
    calls, poke = _recorder()
    wakes = []

    async def wake(join, notice, final):
        wakes.append(join.parent_id)
        _finished(join.parent_id)
        active.add(join.parent_id)

    async def tick(dt):
        return await sup.run_pass(now=T0 + dt, active_ids=lambda: active,
                                  wake=wake, poke=poke, judge=sup.no_judge)

    assert (await tick(0))["woken"] == [parent]
    await cp.post_to_chat(one, "parent", "addendum", "context")
    active.difference_update({parent, one, two})
    _finished(one)
    _finished(two)
    assert (await tick(1))["woken"] == [parent]
    assert wakes == [parent, parent] and root not in wakes
    assert calls == []  # no competing reminder of the parent


async def test_default_wake_runs_parent_with_the_addendum_in_context(env, monkeypatch):
    from app.utils import server_turn as st
    from tests.test_server_turn import factory, text, DONE, resolve, wait_done
    _, parent = env
    one, two = await _tree(parent)
    for cid in (one, two):
        await cp.post_to_chat(cid, "parent", "report", "context")
    active = {one, two}
    seen = {}
    real_start = st.start_server_turn

    async def start(cid, trigger=None, **kw):
        return await real_start(cid, trigger, **kw,
                                stream_factory=factory([text("updated answer"), DONE], seen),
                                resolve_model=resolve)

    monkeypatch.setattr(st, "start_server_turn", start)
    await sup.run_pass(now=T0, active_ids=lambda: active, judge=sup.no_judge)
    await wait_done(parent)
    await cp.post_to_chat(one, "parent", "late correction: the result is different", "context")
    active.clear()
    _finished(one)
    _finished(two)
    out = await sup.run_pass(now=T0 + 1, active_ids=lambda: active, judge=sup.no_judge)
    assert out["woken"] == [parent]
    await wait_done(parent)
    assert "late correction: the result is different" in seen["body"]["question"]
    assert "incorporate useful corrections" in seen["body"]["question"]


async def test_parent_handoff_moves_pending_addendum_batch(env):
    _, parent = env
    one, two = await _tree(parent)
    for cid in (one, two):
        await cp.post_to_chat(cid, "parent", "report", "context")
    calls, poke = _recorder()
    wakes = []

    async def wake(join, notice, final):
        wakes.append(join.parent_id)
        _finished(join.parent_id)

    await sup.run_pass(now=T0, active_ids=lambda: [one, two], wake=wake,
                       poke=poke, judge=sup.no_judge)
    new = _standin("Continuation")
    sj.transfer(parent, new)
    await cp.post_to_chat(one, "parent", "addendum after handoff", "context")
    _finished(one)
    _finished(two)
    _finished(new)
    out = await sup.run_pass(now=T0 + 1, wake=wake, poke=poke, judge=sup.no_judge)
    assert out["woken"] == [new] and wakes == [parent, new]


@pytest.mark.parametrize("remote", [True, False])
async def test_no_wake_while_child_runs_elsewhere_or_parent_was_stopped(env, remote):
    from tests.test_server_turn import B, _disk, _write
    _, parent = env
    one, two = await _tree(parent)
    for cid in (one, two):
        await cp.post_to_chat(cid, "parent", "report", "context")
    calls, poke = _recorder()
    wakes = []

    async def wake(join, notice, final):
        wakes.append(join.parent_id)
        _finished(parent)

    await sup.run_pass(now=T0, active_ids=lambda: [one, two], wake=wake,
                       poke=poke, judge=sup.no_judge)
    await cp.post_to_chat(one, "parent", "addendum", "context")
    _finished(one)
    _finished(two)
    if not remote:
        raw = _disk(B, parent)
        last = next(m for m in reversed(raw["messages"]) if m["role"] == "assistant")
        last["turnStatus"] = "stopped"
        _write(B, parent, raw)

    async def outcome(cid):
        if remote and cid == two:
            return {"status": "running", "elsewhere": True}
        return sup._outcome_sync(cid)

    out = await sup.run_pass(now=T0 + 1, outcome=outcome, wake=wake,
                             poke=poke, judge=sup.no_judge)
    assert out["woken"] == [] and wakes == [parent]
