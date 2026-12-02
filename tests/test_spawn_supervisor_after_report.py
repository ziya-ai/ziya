"""A child's report ends its parent's wait, whatever the child does next
(app/utils/spawn_supervisor.py: ``after_report``; ``owes_nothing`` in
app/utils/spawn_join.py).

Reported 2026-12-01, tree bfccac1e: five children posted their reports and
went on working in the same turn (the completeness check sent them back for
an open item).  Those turns then died: two of an unreachable endpoint, three
cancelled as hung.  The parent was held until the last of them was
cancelled, eighteen minutes after the last report, and was then told "all 6
have finished; 6 of 6 reported", each "finished; reported".  The supervisor
never read how a reported child's turn ended, so nothing restarted them and
the outage was not recorded, while the sidebar, which reads how the last
turn ended, showed them red.

Now the parent is resumed when every child has reported or been given up
on; a child still working is followed from the tree; one whose turn was cut
off after its report is restarted to finish, and what it adds reaches the
parent as a later post.

Same harness as tests/test_spawn_supervisor.py.
"""
import pytest

from app.utils import chat_post as cp
from app.utils import chat_spawn as sp
from app.utils import spawn_join as sj
from app.utils import spawn_supervisor as sup

from tests.test_chat_spawn import ITEMS, _ask, spawn, starter  # noqa: F401
from tests.test_server_turn import (  # noqa: F401 -- env is a fixture
    B, DONE, _disk, _write, env, sse, text, wait_done,
)
from tests.test_spawn_supervisor import (
    T0, _log_actions, _real_poke, _recorder, _tree, _wake,
)
from tests.test_spawn_supervisor_credential_lapse import _died_of_lapse, _finished
from tests.test_spawn_supervisor_outage_recovery import _cut_off, _errored


@pytest.fixture(autouse=True)
def _clean(monkeypatch):
    monkeypatch.delenv("ZIYA_SPAWN_SUPERVISOR", raising=False)
    sp._reset_for_tests()
    yield
    sp._reset_for_tests()


def _waker():
    notices = []

    async def wake(join, notice, final):
        notices.append(notice)
    return notices, wake


async def _pass(now, poke, wake=_wake, **kw):
    return await sup.run_pass(now=now, wake=wake, poke=poke, judge=sup.no_judge, **kw)


async def test_a_parent_is_resumed_while_a_reported_child_is_still_working(env):
    _src, parent = env
    one, two = await _tree(parent)
    sj.note_report(one, parent)
    notices, wake = _waker()
    calls, poke = _recorder()
    # Control: two is running and has not reported, so the parent waits.
    out = await _pass(T0, poke, wake, active_ids=lambda: [two])
    assert out["woken"] == [] and notices == []
    sj.note_report(two, parent)
    out = await _pass(T0 + 1, poke, wake, active_ids=lambda: [two])
    assert out["woken"] == [parent]
    assert "2 of 2 reported; 1 of them is still working" in notices[0]
    assert "Anything it adds will be posted here later" in notices[0]
    assert "Do not wait for the ones still working" in notices[0]
    assert notices[0].count("finished; reported") == 1          # one, whose turn ended
    # two is followed from the tree, which stays open for it.
    assert list(sup._roots[parent].aftercare) == [two]
    assert two in sup._nodes()
    assert calls == []


async def test_a_turn_cut_off_after_the_report_is_restarted_and_the_parent_is_not_held(env):
    _src, parent = env
    one, two = await _tree(parent)
    for cid in (one, two):
        sj.note_report(cid, parent)
    _finished(one)
    _cut_off(two)                             # died after it reported
    notices, wake = _waker()
    calls, poke = _recorder()
    out = await _pass(T0, poke, wake)
    assert out["woken"] == [parent] and out["failed"] == []     # not held by two
    assert "1 of them is still working" in notices[0]
    assert list(sup._roots[parent].aftercare) == [two] and calls == []
    _finished(parent)                         # the resumed parent answers
    out = await _pass(T0 + sup.DIED_DELAYS[0] + 1, poke, wake)
    assert out["poked"] == [two] and [c[:2] for c in calls] == [(two, "died")]
    body = calls[0][2]
    assert "as an addendum" in body and "not waiting for you" in body
    assert "post your report" not in body
    assert sup._roots[parent].retried == 1
    assert any('"after_report": true' in line
               for line in sup._log_path(parent).read_text().splitlines())


async def test_a_reported_child_whose_turn_completed_is_left_alone(env):
    """Control for the restart above: the same passes, the turn complete."""
    _src, parent = env
    one, two = await _tree(parent)
    for cid in (one, two):
        sj.note_report(cid, parent)
        _finished(cid)
    notices, wake = _waker()
    calls, poke = _recorder()
    out = await _pass(T0, poke, wake)
    assert out["woken"] == [parent]
    assert "all 2 have finished; 2 of 2 reported" in notices[0]
    assert sup._roots[parent].aftercare == {}
    _finished(parent)
    await _pass(T0 + 3600, poke, wake)
    assert calls == []


async def test_the_restarted_turn_runs_and_its_addendum_resumes_the_parent_once(env):
    _src, parent = env
    (one,) = await _tree(parent, ITEMS[:1])
    await cp.post_to_chat(one, "parent", "one's report", "context")
    _cut_off(one)
    notices, wake = _waker()
    await _pass(T0, _real_poke(), wake)
    assert notices and one in sup._roots[parent].aftercare
    _finished(parent)
    out = await _pass(T0 + sup.DIED_DELAYS[0] + 1, _real_poke(), wake)
    assert out["poked"] == [one]
    await wait_done(one)
    before = len(notices)
    await cp.post_to_chat(one, "parent", "one more finding", "context")
    posts = [m for m in _disk(B, parent)["messages"] if m.get("role") == "peer"
             and "one more finding" in m.get("content", "")]
    assert len(posts) == 1                                       # recorded as an aside
    out = await _pass(T0 + 200, _real_poke(), wake)
    assert len(notices) == before + 1 and out["woken"] == [parent]
    assert "addendum" in notices[-1]
    out = await _pass(T0 + 201, _real_poke(), wake)
    assert out["woken"] == [] and len(notices) == before + 1


async def test_the_tree_stays_open_while_a_child_is_followed_and_closes_after(env):
    _src, parent = env
    (one,) = await _tree(parent, ITEMS[:1])
    sj.note_report(one, parent)
    _cut_off(one)
    calls, poke = _recorder()
    await _pass(T0, poke)                                        # the parent is resumed
    _finished(parent)                                            # and answers
    # Past the root's own wait, so the root is looked at again in this pass:
    # without the following it closes here.
    out = await _pass(T0 + sup.DIED_DELAYS[0] + 1, poke)
    assert out["closed"] == [] and parent in sup._roots          # one is still followed
    assert out["poked"] == [one]
    _finished(one)                                               # its restarted turn ends
    out = await _pass(T0 + sup.DIED_DELAYS[0] + 2, poke)
    assert out["closed"] == [parent] and [c[0] for c in calls] == [one]


async def test_a_reported_child_cut_off_again_and_again_is_dropped_not_failed(env):
    _src, parent = env
    (one,) = await _tree(parent, ITEMS[:1])
    sj.note_report(one, parent)
    _errored(one)
    calls, poke = _recorder()
    now = T0
    for i in range(12):
        now += 600
        await _pass(now, poke)
        if i == 0:
            _finished(parent)                 # the resumed parent answers
    assert [c[0] for c in calls] == [one] * sup.MAX_POKES
    root = sup._roots.get(parent)
    assert root is None or (root.aftercare == {} and root.failed == [])
    acts = _log_actions(parent)
    assert "after_report_ended" in acts and "failed" not in acts


async def test_an_outage_death_after_the_report_is_recorded_and_released_with_the_rest(env):
    _src, parent = env
    (one,) = await _tree(parent, ITEMS[:1])
    sj.note_report(one, parent)
    _died_of_lapse(one)
    calls, poke = _recorder()

    async def valid():
        return True, "Authenticated"
    await _pass(T0, poke)
    root = sup._roots[parent]
    assert root.outage_at is not None and root.auth_wait is True
    assert [cid for cid, _n in sup._infra_waiting(parent)] == [one]
    assert "outage" in _log_actions(parent)
    out = await _pass(T0 + 5, poke, verify=valid)
    assert out["poked"] == [one] and calls[0][1] == "infra"
    assert root.retried == 0


async def test_following_survives_the_server(env):
    _src, parent = env
    (one,) = await _tree(parent, ITEMS[:1])
    sj.note_report(one, parent)
    _cut_off(one)
    _calls, poke = _recorder()
    await _pass(T0, poke)
    state = sup._serialize(parent)
    assert [c["id"] for c in state["rootState"]["aftercare"]] == [one]
    sup._roots.clear()
    sj._joins.clear()
    sup._restore(state)
    node = sup._roots[parent].aftercare[one]
    assert node.reported and node.after == "open" and node.last_cause == "died"
    # A join saved before ``after`` existed: its reported children are not taken up.
    old = {"root": "r", "rootState": {}, "joins": [{"parent": "p", "children": [
        {"id": "c1", "title": "t", "reported": True}, {"id": "c2", "title": "t"}]}]}
    sup._restore(old)
    kids = sj._joins["p"].children
    assert (kids["c1"].after, kids["c2"].after) == ("done", "")


async def test_switched_off_a_reported_childs_turn_is_not_looked_at(env, monkeypatch):
    monkeypatch.setenv("ZIYA_SPAWN_SUPERVISOR", "0")
    _src, parent = env
    (one,) = await _tree(parent, ITEMS[:1])
    sj.note_report(one, parent)
    _cut_off(one)
    notices, wake = _waker()
    calls, poke = _recorder()
    out = await _pass(T0, poke, wake)
    assert out["woken"] == [parent] and "all 1 have finished" in notices[0]
    _finished(parent)
    await _pass(T0 + 3600, poke, wake)
    assert calls == []


def test_status_shows_who_is_followed_and_children_are_told():
    root = sup._roots["r"] = sup._Root("r")
    root.aftercare["c"] = sj._Child(title="Later", reported=True, after="open")
    (tree,) = sup.status()
    assert [n["id"] for n in tree["afterReport"]] == ["c"]
    assert sup.status(compact=True)[0]["afterReport"] == 1
    assert sup._root_for("c") == "r"
    footer = sj.report_footer("Parent", "p1")
    assert "stops waiting for you when you post" in footer and "addendum" in footer
