"""An outage must not consume a supervised tree, and what it did consume must
be recoverable in place (app/utils/spawn_supervisor.py).

User report, 2026-12-01, another host: a four-hour endpoint and credential
fault cost an unattended tree twenty children.  Each was restarted three
times inside the fault and given up; parents were resumed without them;
``replace`` refused the failed nodes, ``adopt`` on the live root found no
children and on its predecessor built a second, overlapping tree; and the
duplicates could only be stood down by messages.  Each defect below is
pinned on the outermost surface (the pass's result, the records, the tool),
with a control showing the path ran.

Same harness as tests/test_spawn_supervisor.py.
"""
import asyncio
import inspect

import pytest

import app.agents.chat_turn_relay as relay
from app.utils import chat_post as cp
from app.utils import chat_spawn as sp
from app.utils import spawn_join as sj
from app.utils import spawn_supervisor as sup

from tests.test_chat_spawn import ITEMS, _ask, spawn, starter  # noqa: F401
from tests.test_server_turn import (  # noqa: F401 -- env is a fixture
    B, DONE, _disk, _write, env, sse, text, wait_done,
)
from tests.test_spawn_supervisor import (
    T0, _hand_off, _log_actions, _real_poke, _recorder, _standin, _tree, _wake,
)
from tests.test_spawn_supervisor_credential_lapse import LAPSE, _died_of_lapse, _finished

THREE = ITEMS + [{"title": "Direction three", "instruction": "Pursue direction three."}]


@pytest.fixture(autouse=True)
def _clean(monkeypatch):
    monkeypatch.delenv("ZIYA_SPAWN_SUPERVISOR", raising=False)
    sp._reset_for_tests()
    yield
    sp._reset_for_tests()


def _cut_off(cid):
    """The record as a connection the provider closed in mid-stream leaves
    it: the last turn is ``interrupted`` and carries no error text."""
    raw = _disk(B, cid)
    raw["messages"].append({"id": f"a-cut-{len(raw['messages'])}", "role": "assistant",
                            "content": "partial", "turnStatus": "interrupted", "timestamp": 1})
    _write(B, cid, raw)


def _errored(cid, error="boom"):
    raw = _disk(B, cid)
    raw["messages"].append({"id": f"a-err-{len(raw['messages'])}", "role": "assistant",
                            "content": f"⚠️ This turn ended with an error: {error}",
                            "turnStatus": "error", "turnError": error, "timestamp": 1})
    _write(B, cid, raw)


async def _passes(poke, start=T0, hours=2.0, step=600.0, **kw):
    now, results = start, []
    while now < start + hours * 3600:
        now += step
        results.append((now, await sup.run_pass(now=now, wake=_wake, poke=poke,
                                                judge=sup.no_judge, **kw)))
    return now, results


# ── a death with no error text, inside an outage ──────────────────────────

async def test_a_turn_cut_off_during_an_outage_is_probed_not_restarted(env):
    _src, parent = env
    one, two = await _tree(parent)
    _died_of_lapse(one)                      # the outage, seen on one child
    _cut_off(two)                            # the other died with no error text
    assert sup.classify(sup._outcome_sync(two)) == ("died", "")      # control: alone, a death
    calls, poke = _recorder()
    await _passes(poke)
    children = sj._joins[parent].children
    assert children[two].pokes == 0 and not children[two].failed
    assert children[two].last_cause == "infra" and children[two].probes >= 1
    assert all(c[1] == "infra" for c in calls if c[0] == two)
    assert "failed" not in _log_actions(parent)
    root = sup._roots[parent]
    assert root.outage_at is not None and "authentication" in root.outage_kind
    # The root's record was told once, and told what to do.
    notes = [m for m in _disk(B, parent)["messages"]
             if m.get(sup.NOTICE_FLAG) and "unreachable" in m["content"]]
    assert len(notes) == 1 and "mwinit" in notes[0]["content"]
    assert _log_actions(parent).count("outage") == 1


async def test_the_same_cut_off_outside_an_outage_is_a_restart(env):
    """Positive control for the outage reading: with no outage seen in the
    tree, a cut-off turn is restarted and the restart is counted."""
    _src, parent = env
    (one,) = await _tree(parent, ITEMS[:1])
    _cut_off(one)
    calls, poke = _recorder()
    await _passes(poke, hours=0.5)
    child = sj._joins[parent].children[one]
    assert child.pokes >= 1 and child.last_cause == "died"
    assert calls and calls[0][1] == "died"
    assert sup._roots[parent].outage_at is None
    assert not any(m.get(sup.NOTICE_FLAG) and "unreachable" in m["content"]
                   for m in _disk(B, parent)["messages"])


async def test_a_cut_off_turn_long_after_the_outage_is_a_restart_again(env):
    _src, parent = env
    one, two = await _tree(parent)
    _died_of_lapse(one)
    calls, poke = _recorder()
    await sup.run_pass(now=T0, wake=_wake, poke=poke, judge=sup.no_judge)
    assert sup.outage_active(sup._roots[parent], T0 + sup.OUTAGE_WINDOW_S - 1)
    # The outage ends; one's probe turn ran and it reported.  Much later two
    # dies with no error text: a death of its own.
    sj.note_report(one, parent)
    _finished(one)
    _cut_off(two)
    later = T0 + sup.OUTAGE_WINDOW_S + 7200
    await _passes(poke, start=later, hours=0.5)
    child = sj._joins[parent].children[two]
    assert child.last_cause == "died" and child.pokes >= 1
    assert sup._roots[parent].outage_at is None and sup._roots[parent].outage_told is False


async def test_one_probe_per_tree_per_pass(env):
    """The service is tested by one turn; the dead nodes come back one per
    pass once it answers, not all in the same second."""
    _src, parent = env
    ids = await _tree(parent, THREE)
    for cid in ids:
        _died_of_lapse(cid)
    calls, poke = _recorder()
    _now, results = await _passes(poke, hours=1.0)
    per_pass = [len(r["poked"]) for _t, r in results]
    assert max(per_pass) == 1, per_pass
    assert {c[0] for c in calls} == set(ids)               # the probes rotate over them
    assert [c[0] for c in calls[:3]] == ids                # least-probed first
    assert all(c[1] == "infra" for c in calls)
    assert sup._roots[parent].retried == 0


async def test_an_outage_death_under_a_cap_is_probed_in_the_pass_a_slot_frees():
    """The gate is per pass, not per node: a node held back by it is not
    charged a probe and is first in line next pass."""
    assert sup.probe_wait_s(0) == sup.INFRA_PROBE_S
    assert sup.read_in_outage(None, T0, "died", "", {}) == ("died", "")
    root = sup._Root("r")
    assert sup.read_in_outage(root, T0, "infra", "connection error", {}) == ("infra", "connection error")
    cut = {"status": "interrupted", "error": ""}
    assert sup.read_in_outage(root, T0 + 10, "died", "", cut)[0] == "infra"
    # A death WITH its own error text is its own, outage or not; so is a
    # turn that never started (a continuation nobody typed into).
    assert sup.read_in_outage(root, T0 + 10, "died", "", {"status": "error", "error": "boom"}) == ("died", "")
    assert sup.read_in_outage(root, T0 + 10, "died", "", {"status": "unanswered", "error": ""}) == ("died", "")
    assert sup.read_in_outage(root, T0 + sup.OUTAGE_WINDOW_S + 1, "died", "", cut) == ("died", "")


# ── retry: a given-up node comes back in place ────────────────────────────

async def test_retry_rearms_a_failed_child_under_a_still_waiting_parent(env):
    _src, parent = env
    one, two = await _tree(parent)
    _errored(one)
    calls, poke = _recorder()
    # two is running throughout, so the parent keeps waiting and one is
    # failed under an open join: the case adopt could not reach.
    _now, _r = await _passes(poke, hours=2.0, active_ids=lambda: [two])
    child = sj._joins[parent].children[one]
    assert child.failed and child.pokes == sup.MAX_POKES                  # control
    assert any(f["id"] == one and f["parent"] == parent for f in sup._roots[parent].failed)
    before = len(calls)

    res = await sup.retry(two, [one], caller=parent)
    assert res["retried"] == [one] and res["root"] == parent and res["notFound"] == []
    assert not child.failed and child.pokes == 0 and child.reason == ""
    assert sup._roots[parent].failed == []
    assert "retried" in _log_actions(parent)
    # Seen ended on one pass, restarted on the next, with a fresh budget.
    for dt, poked in ((100, []), (200, [one])):
        r = await sup.run_pass(now=_now + dt, wake=_wake, poke=poke, judge=sup.no_judge,
                               active_ids=lambda: [two])
        assert r["poked"] == poked
    assert len(calls) == before + 1 and "Restart 1 of" in calls[-1][2]
    # Not a failed node: said so, nothing changed.
    with pytest.raises(sup.RetryError):
        await sup.retry(parent, [two])
    with pytest.raises(sup.RetryError):
        await sup.retry(_standin())


async def test_retry_waits_a_resumed_parent_on_the_node_again(env):
    """The parent was woken without the failed child and its join closed.
    Retry re-creates the join, and the parent is woken again when the
    child reports."""
    _src, parent = env
    one, two = await _tree(parent)
    _errored(one)
    sj.note_report(two, parent)
    woken = []

    async def wake(join, notice, final):
        woken.append(notice)
    calls, poke = _recorder()
    now = T0
    for _ in range(12):                      # three restarts a minute, 5 and 15 min apart
        now += 600
        await sup.run_pass(now=now, wake=wake, poke=poke, judge=sup.no_judge)
    assert not sj.pending(parent) and len(woken) == 1                     # control
    assert "did not deliver" in woken[0] and 'action="retry"' in woken[0]
    assert sup._roots[parent].resumed

    res = await sup.retry(parent)                                         # every failed node
    assert res["retried"] == [one] and sj.pending(parent)
    assert list(sj._joins[parent].children) == [one] and sj.root_of(one) == parent
    # The closed-join case is the one replace refuses; retry is the way back.
    with pytest.raises(sup.ReplaceError):
        await sup.replace(two, _standin())
    await sup.run_pass(now=now + 100, wake=wake, poke=poke, judge=sup.no_judge)
    r = await sup.run_pass(now=now + 200, wake=wake, poke=poke, judge=sup.no_judge)
    assert r["poked"] == [one]
    out = await cp.post_to_chat(one, "parent", "late findings", "context")
    assert out["join"] == {"reported": 1, "total": 1}
    r = await sup.run_pass(now=now + 300, wake=wake, poke=poke, judge=sup.no_judge)
    assert r["woken"] == [parent] and len(woken) == 2 and "1 of 1 reported" in woken[1]


# ── retire: stop a duplicate ──────────────────────────────────────────────

async def test_retire_stops_a_running_child_and_settles_it(env):
    _src, parent = env
    gate = asyncio.Event()
    _ask(parent)
    out = await spawn(parent, ITEMS, report=True, watch_join=False,
                      start_turn=starter([text("working"), text("more"), DONE],
                                         gate=gate, gate_after=1))
    one, two = [c["conversationId"] for c in out["children"]]
    await asyncio.sleep(0.05)
    assert one in relay.active_conversation_ids()                        # control: running
    with pytest.raises(sup.RetireError):
        await sup.retire(one, caller=_standin())                         # not in the tree

    res = await sup.retire(one, caller=parent)
    assert res["retired"] == one and res["stopped"] is True
    await wait_done(one)
    assert _disk(B, one)["messages"][-1]["turnStatus"] == "stopped"
    child = sj._joins[parent].children[one]
    assert child.failed and "retired" in child.reason
    assert "retired" in _log_actions(parent)
    gate.set()
    await wait_done(two)
    sj.note_report(two, parent)
    calls, poke = _recorder()
    woken = []

    async def wake(join, notice, final):
        woken.append(notice)
    r = await sup.run_pass(now=T0 + 3600, wake=wake, poke=poke, judge=sup.no_judge)
    assert r["woken"] == [parent] and not calls                           # never restarted
    assert "retired by" in woken[0]
    with pytest.raises(sup.RetireError):
        await sup.retire(two, caller=parent)                              # already reported


# ── adopt: through a person's handoff, and into a tree that exists ────────

async def test_adopt_resolves_the_root_through_a_handoff_a_person_committed(env):
    """The live root is where the tree is built; the old root is aliased so
    a child's report to its recorded parent counts, and no second tree is
    rooted at the predecessor."""
    _src, parent = env
    _ask(parent)
    out = await spawn(parent, ITEMS)                                     # unsupervised
    one, two = [c["conversationId"] for c in out["children"]]
    for cid in (one, two):
        await wait_done(cid)
    new = _standin("Target (2)")
    raw = _disk(B, new)
    raw.update(lineageKind="handoff", branchedFrom=parent)
    _write(B, new, raw)
    _hand_off(parent, new)
    calls, poke = _recorder()
    async def fake_pass(**kw):
        return {}
    import unittest.mock as mock
    with mock.patch.object(sup, "run_pass", fake_pass):
        res = await sup.adopt(new)
        again = await sup.adopt(parent)                                  # from the old root
    assert res["adopted"] is True and res["root"] == new
    assert set(sj._joins[new].children) == {one, two} and parent not in sj._joins
    assert again["adopted"] is False and again["root"] == new
    assert "followed_handoff" in _log_actions(new)
    # The pass has nothing to follow and logs no failure to follow.
    r = await sup.run_pass(now=T0, wake=_wake, poke=poke, judge=sup.no_judge)
    assert r["followed"] == [] and "handoff_not_followed" not in _log_actions(new)
    assert set(sup._roots) == {new}
    # A report addressed to the recorded parent is counted for the tree.
    out = await cp.post_to_chat(one, "parent", "one's findings", "context")
    assert out["join"] == {"reported": 1, "total": 2}
    assert sj._joins[new].children[one].reported


async def test_adopt_adds_children_a_supervised_tree_does_not_hold(env):
    _src, parent = env
    one, two = await _tree(parent)                                       # supervised
    assert set(sj._joins[parent].children) == {one, two}
    _ask(parent)
    more = await spawn(parent, [{"title": "Later", "instruction": "later"}])   # report=false
    three = more["children"][0]["conversationId"]
    await wait_done(three)
    import unittest.mock as mock
    async def fake_pass(**kw):
        return {}
    with mock.patch.object(sup, "run_pass", fake_pass):
        res = await sup.adopt(parent)
    assert res["adopted"] is True and res["merged"] is True and res["children"] == 1
    assert set(sj._joins[parent].children) == {one, two, three}
    assert set(sup._roots) == {parent}                                   # one tree
    with mock.patch.object(sup, "run_pass", fake_pass):
        assert (await sup.adopt(parent))["adopted"] is False


# ── status ────────────────────────────────────────────────────────────────

async def test_compact_status_summarises_a_tree(env):
    _src, parent = env
    one, two = await _tree(parent)
    _died_of_lapse(one)
    sj.note_report(two, parent)
    calls, poke = _recorder()
    await sup.run_pass(now=T0, wake=_wake, poke=poke, judge=sup.no_judge)
    (tree,) = sup.status(parent, compact=True)
    assert tree["root"] == parent and tree["joins"] == 1
    assert tree["children"] == {"silent": 1, "reported": 1}
    assert tree["outage"]["kind"].startswith("authentication") and tree["failed"] == []
    (full,) = sup.status(parent)
    assert full["outage"] == tree["outage"] and len(full["joins"][0]["children"]) == 2


# ── the tool ──────────────────────────────────────────────────────────────

def test_the_tool_offers_retry_retire_and_compact_status():
    """Fails until the diff for app/mcp/tools/chat_supervise_tool.py is applied."""
    import app.mcp.tools.chat_supervise_tool as t
    src = inspect.getsource(t)
    assert "spawn_supervisor.retry(" in src and "spawn_supervisor.retire(" in src
    assert "compact=bool(kwargs.get(\"compact\"))" in src
    fields = t.ChatSuperviseInput.model_fields
    assert {"node_ids", "compact"} <= set(fields)
    assert "'retry'" in (fields["action"].description or "")
