"""A credential lapse must not end a supervised tree, and a handoff made
after one must be followed (app/utils/spawn_supervisor.py).

Reported 2026-11-30: a parent waiting on reporting children ran out of
context during a credential lapse and was not continued.  Once the person
handed it off from the drawer, nothing took the tree up again, and
``chat_supervise(action="adopt")`` from the continuation found no tree.

Three defects, each pinned on the outermost surface (the pass's result and
the records):

1. A turn that died because the model service was unreachable classified
   as ``died`` and was restarted after 1, 5 and 15 minutes, then failed;
   the parent likewise, and the tree closed.  A lapse of twenty minutes
   ended the run.  Now the node is probed at 5, 10, 20 ... 60 minutes with
   no attempt counted, for as long as the lapse lasts.
2. With the tree closed, the handoff a person committed was not followed.
   Keeping the tree open through the lapse is the fix; the commit also
   requests a pass so the continuation takes over at once.
3. ``adopt`` climbed ``spawnedBy`` only, so a handoff continuation (no
   ``spawnedBy``; ``lineageKind: handoff``) was "a conversation with no
   children".  It now climbs through the continuation to its source.

Same harness as tests/test_spawn_supervisor.py: real records, the real
relay and server turn; only the model stream and the clock are replaced.
"""
import asyncio
import inspect

import pytest

from app.utils import chat_post as cp
from app.utils import chat_spawn as sp
from app.utils import infra_errors
from app.utils import server_turn as st
from app.utils import spawn_join as sj
from app.utils import spawn_supervisor as sup

from tests.test_chat_spawn import ITEMS, _ask, spawn, starter  # noqa: F401
from tests.test_server_turn import (  # noqa: F401 -- env is a fixture
    B, DONE, _disk, _write, env, factory, resolve, sse, text, wait_done,
)
from tests.test_spawn_supervisor import (
    T0, _hand_off, _log_actions, _real_poke, _recorder, _standin, _tree, _wake,
)

LAPSE = ("ExpiredTokenException: The security token included in the request is "
         "expired. Run 'mwinit' to refresh your credentials.")
LAPSED = [text("partial"), sse({"error": LAPSE, "error_type": "authentication_error"}), DONE]
# Longer than the restart budget (1 + 5 + 15 min) and the wake budget last.
THREE_HOURS = 3 * 3600.0


@pytest.fixture(autouse=True)
def _clean(monkeypatch):
    monkeypatch.delenv("ZIYA_SPAWN_SUPERVISOR", raising=False)
    sp._reset_for_tests()
    yield
    sp._reset_for_tests()


def _died_of_lapse(cid):
    """The record as a turn that died of the lapse leaves it."""
    raw = _disk(B, cid)
    raw["messages"].append({"id": f"a-lapse-{len(raw['messages'])}", "role": "assistant",
                            "content": f"⚠️ This turn ended with an error: {LAPSE}",
                            "turnStatus": "error", "turnError": LAPSE, "timestamp": 1})
    _write(B, cid, raw)


def _finished(cid):
    """The record as a turn that ran to its end leaves it."""
    raw = _disk(B, cid)
    raw["messages"].append({"id": f"a-done-{len(raw['messages'])}", "role": "assistant",
                            "content": "done", "turnStatus": "complete", "timestamp": 2})
    _write(B, cid, raw)


async def _hours_of_lapse(poke, start=T0, hours=THREE_HOURS, step=600.0):
    """Passes every ten minutes while the lapse lasts; the poke is a
    recorder, so a probed turn never runs and the record stays as it was."""
    now = start
    results = []
    while now < start + hours:
        now += step
        results.append(await sup.run_pass(now=now, wake=_wake, poke=poke, judge=sup.no_judge))
    return now, results


# ── the text classifier the supervisor keys on ────────────────────────────

@pytest.mark.parametrize("err, kind", [
    (LAPSE, "authentication_error"),
    ("UnrecognizedClientException: The security token included in the request is invalid",
     "authentication_error"),
    ("EndpointConnectionError: Could not connect to the endpoint URL", "connection_error"),
    ("CredentialRetrievalError: ... failed to initialize iibs client: Request to IDP URL "
     "https://idp.example did not redirect. Status code: 401.", "authentication_error"),
    ("ThrottlingException: Too many requests", "throttling"),
])
def test_an_outage_is_recognised_from_the_saved_error_text(err, kind):
    assert infra_errors.infra_kind_text(err) == kind
    assert sup.classify({"status": "error", "error": err})[0] == "infra"


@pytest.mark.parametrize("err", [
    "boom", "ValueError: bad input", "",
    "prompt is too long: 1003527 tokens > 1000000 maximum",       # overflow, not an outage
    "Tool 'x' produced 1200 tokens",                              # "token" alone is not
])
def test_other_errors_are_not_outages(err):
    assert infra_errors.infra_kind_text(err) == ""
    assert sup.classify({"status": "error", "error": err})[0] != "infra"


# ── a child ───────────────────────────────────────────────────────────────

async def test_a_child_that_died_of_a_lapse_is_probed_not_failed(env):
    _src, parent = env
    (one,) = await _tree(parent, ITEMS[:1], start_turn=starter(LAPSED))
    assert _disk(B, one)["messages"][-1]["turnError"].startswith("ExpiredToken")   # control
    calls, poke = _recorder()
    now, results = await _hours_of_lapse(poke)
    child = sj._joins[parent].children[one]
    assert not child.failed and child.pokes == 0
    assert not any(r["failed"] for r in results)
    # Probed a few times an hour with a doubling wait, not every pass.
    assert all(c[1] == "infra" for c in calls)
    assert 3 <= len(calls) <= 6, [c[1] for c in calls]
    assert child.probes == len(calls)
    assert "model service was unreachable" in calls[0][2] and "probe 1" in calls[0][2]
    acts = _log_actions(parent)
    assert "failed" not in acts and acts.count("poked") == len(calls)
    # Positive control: the same hours with an ordinary error fail the child.
    raw = _disk(B, one)
    raw["messages"][-1]["turnError"] = "boom"
    _write(B, one, raw)
    now, results = await _hours_of_lapse(poke, start=now)
    assert child.failed and child.pokes == sup.MAX_POKES


async def test_once_the_service_is_back_the_probe_restarts_it_and_the_run_goes_on(env):
    _src, parent = env
    one, two = await _tree(parent, start_turn=starter(LAPSED))
    sj.note_report(two, parent)
    _finished(two)                           # two's reporting turn ended complete
    calls, poke = _recorder()
    now, _r = await _hours_of_lapse(poke, hours=1800.0)         # one probe is spent
    assert len(calls) == 1 and not sj._joins[parent].children[one].failed
    # The service is back: the next probe's turn runs and the child reports.
    r = await sup.run_pass(now=now + 3600, wake=_wake, poke=_real_poke(), judge=sup.no_judge)
    assert r["poked"] == [one]
    await wait_done(one)
    await cp.post_to_chat(one, "parent", "one's findings", "context")
    woken = []

    async def wake(join, notice, final):
        woken.append(notice)
    r = await sup.run_pass(now=now + 7200, wake=wake, judge=sup.no_judge)
    assert r["woken"] == [parent] and "2 of 2 reported" in woken[0]
    # Probes are not counted as retries in the run's record.
    assert sup._roots[parent].retried == 0


# ── the parent ────────────────────────────────────────────────────────────

async def test_a_root_whose_resumed_turn_died_of_a_lapse_is_not_closed(env):
    _src, parent = env
    ids = await _tree(parent)
    for cid in ids:
        sj.note_report(cid, parent)

    async def wake(join, notice, final):
        mid = sj._write_notice(join.parent_id, notice)
        await st.start_server_turn(
            join.parent_id, {"kind": "spawn_join", "final": final, "messageId": mid},
            stream_factory=factory(LAPSED, {}), resolve_model=resolve)
    r = await sup.run_pass(now=T0, wake=wake, judge=sup.no_judge)
    assert r["woken"] == [parent]
    await wait_done(parent)
    assert _disk(B, parent)["messages"][-1]["turnError"] == LAPSE      # control

    calls, poke = _recorder()
    now, results = await _hours_of_lapse(poke)
    assert not any(r["closed"] for r in results)
    assert parent in sup._roots and sup._roots[parent].pokes == 0
    assert "closed" not in _log_actions(parent)
    assert all(c[1] == "infra" for c in calls) and 3 <= len(calls) <= 6
    # The service is back: the probe's turn completes and the run closes.
    r = await sup.run_pass(now=now + 3600, wake=_wake, poke=_real_poke(), judge=sup.no_judge)
    assert r["poked"] == [parent]
    await wait_done(parent)
    r = await sup.run_pass(now=now + 7200, wake=_wake, poke=poke, judge=sup.no_judge)
    assert r["closed"] == [parent] and _log_actions(parent)[-1] == "closed"


async def test_a_wake_that_raises_an_outage_is_deferred_not_counted(env):
    _src, parent = env
    one, two = await _tree(parent)
    sj.note_report(one, parent)
    sj.note_report(two, parent)
    attempts = []

    async def wake(join, notice, final):
        attempts.append(notice)
        raise RuntimeError("EndpointConnectionError: Could not connect to the endpoint URL")
    now = T0
    for _ in range(3 * sup.MAX_WAKES):
        now += 600.0
        r = await sup.run_pass(now=now, wake=wake, judge=sup.no_judge)
        assert r["closed"] == [] and r["failed"] == []
    assert sj.pending(parent) and sj._joins[parent].wakes == 0
    assert len(attempts) > sup.MAX_WAKES                 # control: it kept trying
    assert "wake_deferred" in _log_actions(parent) and "wake_failed" not in _log_actions(parent)


# ── the reported case ─────────────────────────────────────────────────────

async def test_a_handoff_committed_hours_into_a_lapse_is_followed(env):
    """The parent died of the lapse after its children reported; hours
    later the person hands it off from the drawer.  The continuation must
    take the tree over, which needs the tree to still be open."""
    _src, parent = env
    ids = await _tree(parent)
    for cid in ids:
        sj.note_report(cid, parent)

    async def wake(join, notice, final):
        sj._write_notice(join.parent_id, notice)
        _died_of_lapse(join.parent_id)
    assert (await sup.run_pass(now=T0, wake=wake, judge=sup.no_judge))["woken"] == [parent]
    calls, poke = _recorder()
    now, _r = await _hours_of_lapse(poke)
    assert parent in sup._roots                          # fails on the old code: closed

    new = _standin("Target (2)")
    _hand_off(parent, new)
    r = await sup.run_pass(now=now + 60, wake=_wake, poke=poke, judge=sup.no_judge)
    assert r["followed"] == [new]
    assert new in sup._roots and parent not in sup._roots
    note = next(m for m in _disk(B, new)["messages"] if m.get(sup.NOTICE_FLAG))
    assert "taken over a place" in note["content"]
    # The continuation nobody has typed into is started like any node that
    # did not start, with its own fresh budget.
    r = await sup.run_pass(now=now + 120, wake=_wake, poke=poke, judge=sup.no_judge)
    assert r["poked"] == [new] and calls[-1][0] == new and calls[-1][1] != "infra"


async def test_adopt_from_a_handoff_continuation_finds_the_tree(env):
    """The tree had closed (the old code's outcome of a lapse); the person
    handed the parent off and asked the continuation to be supervised."""
    _src, parent = env
    one, two = await _tree(parent)
    await cp.post_to_chat(one, parent, "one's findings", "context")
    await sup._close(parent, "its root could not be resumed")
    assert sup._roots == {} and not sj.pending(parent)
    new = _standin("Target (2)")
    raw = _disk(B, new)
    raw.update(lineageKind="handoff", branchedFrom=parent)      # as a commit writes it
    _write(B, new, raw)
    _hand_off(parent, new)

    passes = []

    async def fake_pass(**kw):
        passes.append(1)
        return {}
    import unittest.mock as mock
    with mock.patch.object(sup, "run_pass", fake_pass):
        res = await sup.adopt(new)                               # fails on the old code
        await asyncio.sleep(0.02)
    # The tree is built where the role is: at the continuation, not at the
    # source it continues (changed 2026-12-01; before, the joins were built
    # under the source and the first pass moved them, which left a second
    # tree rooted at the source when the live root was already supervised).
    assert res["adopted"] is True and res["root"] == new and passes == [1]
    assert set(sj._joins[new].children) == {one, two} and parent not in sj._joins
    assert sj._joins[new].children[one].reported
    assert new in sup._roots and parent not in sup._roots and sj.pending(new)
    calls, poke = _recorder()
    r = await sup.run_pass(now=T0, wake=_wake, poke=poke, judge=sup.no_judge)
    assert r["followed"] == []                                   # nothing left to move
    assert (await sup.adopt(new))["adopted"] is False            # already supervised


async def test_a_commit_requests_a_pass_for_a_node_and_nothing_otherwise(env):
    _src, parent = env
    one, _two = await _tree(parent)
    passes = []

    async def fake_pass(**kw):
        passes.append(1)
        return {}
    import unittest.mock as mock
    with mock.patch.object(sup, "run_pass", fake_pass):
        sup.ensure_loop()
        await asyncio.sleep(0.05)              # a turn-end hook may have asked for one
        before = len(passes)
        # From a worker thread, as the sync endpoint runs.
        assert await asyncio.to_thread(sup.on_handoff_committed, one) is True
        await asyncio.sleep(0.05)
        assert len(passes) == before + 1
        assert await asyncio.to_thread(sup.on_handoff_committed, "not-a-node") is False
        assert await asyncio.to_thread(sup.on_handoff_committed, "") is False
        await asyncio.sleep(0.05)
        assert len(passes) == before + 1


def test_the_commit_endpoint_calls_the_hook():
    """Fails until the diff for app/api/handoff.py is applied."""
    import app.api.handoff as api
    src = inspect.getsource(api.commit_handoff)
    at = src.index("on_handoff_committed(chat_id)")
    assert src.rindex('src["handedOffTo"] = child_id', 0, at) < at
