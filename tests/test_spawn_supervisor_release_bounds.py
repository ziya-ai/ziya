"""A tree released after a credential lapse is restarted once, not in a loop.

``_release`` (the credential check passing, or a person asking) lifts a
tree's outage waits so its dead nodes come back together.  Three things
made that a restart storm (pre-restart audit, 2026-12-02):

1. For the ten minutes a release lasts, a node seen dead of an outage was
   restarted with no wait on every pass: 30 passes a second apart made 30
   restarts of one node.
2. Each death that read as an expired credential set the tree waiting on
   the credential again, so when the ten minutes ended the next check
   released it again.
3. Bedrock's token-rate throttle ("Too many tokens") was read as an expired
   credential, because the classifier tested ``token`` before ``throttl``.
   The credential check passes during a throttle, so every waiting node was
   sent back into the throttling service with no backoff.

Also here: while the credential check says the credential is not valid, a
tree is probed by one turn an hour, not by one per waiting node.

Same harness as tests/test_spawn_supervisor.py: real records, a recording
poke, a simulated clock.
"""
import pytest

from app.utils import chat_spawn as sp
from app.utils import spawn_join as sj
from app.utils import spawn_supervisor as sup
from app.utils.infra_errors import infra_kind_text

from tests.test_chat_spawn import ITEMS, _ask, spawn, starter  # noqa: F401
from tests.test_server_turn import (  # noqa: F401 -- env is a fixture
    B, DONE, _disk, _write, env, sse, text, wait_done,
)
from tests.test_spawn_supervisor import T0, _log_actions, _recorder, _tree, _wake
from tests.test_spawn_supervisor_credential_lapse import LAPSE, _died_of_lapse, _finished

THREE = ITEMS + [{"title": "Direction three", "instruction": "Pursue direction three."}]
TOKEN_THROTTLE = ("ThrottlingException: An error occurred (ThrottlingException) when calling "
                  "the ConverseStream operation: Too many tokens, please wait before trying again.")


@pytest.fixture(autouse=True)
def _clean(monkeypatch):
    monkeypatch.delenv("ZIYA_SPAWN_SUPERVISOR", raising=False)
    sp._reset_for_tests()
    yield
    sp._reset_for_tests()


async def _valid():
    return True, "Authenticated as arn:test"


async def _expired():
    return False, "Midway credentials have expired"


async def _pass(now, poke, **kw):
    return await sup.run_pass(now=now, wake=_wake, poke=poke, judge=sup.no_judge, **kw)


def _died(cid, error):
    raw = _disk(B, cid)
    raw["messages"].append({"id": f"a-err-{len(raw['messages'])}", "role": "assistant",
                            "content": f"⚠️ This turn ended with an error: {error}",
                            "turnStatus": "error", "turnError": error, "timestamp": 1})
    _write(B, cid, raw)


async def _released_tree(parent, poke):
    """One child dead of the lapse, seen, then released by a passing check."""
    (one,) = await _tree(parent, ITEMS[:1])
    _died_of_lapse(one)
    await _pass(T0, poke, verify=_valid)                      # the death is seen
    assert sup._roots[parent].auth_wait is True
    out = await _pass(T0 + 61, poke, verify=_valid)           # valid: released, restarted
    assert out.get("released") == [one] and out["poked"] == [one]
    return one


# ── 3. the classifier ─────────────────────────────────────────────────────

@pytest.mark.parametrize("error, kind", [
    (TOKEN_THROTTLE, "throttling"),
    ("ThrottlingException: Too many requests", "throttling"),
    (LAPSE, "authentication_error"),
    ("UnrecognizedClientException: The security token included in the request is invalid",
     "authentication_error"),
])
def test_a_token_rate_throttle_is_a_throttle_not_an_expired_credential(error, kind):
    assert infra_kind_text(error) == kind


async def test_a_throttled_node_does_not_set_the_tree_waiting_on_the_credential(env):
    _src, parent = env
    (one,) = await _tree(parent, ITEMS[:1])
    _died(one, TOKEN_THROTTLE)
    calls, poke = _recorder()
    checks = []

    async def verify():
        checks.append(1)
        return True, "Authenticated as arn:test"

    await _pass(T0, poke, verify=verify)
    await _pass(T0 + 120, poke, verify=verify)
    child = sj._joins[parent].children[one]
    assert child.last_cause == "infra" and child.since is not None      # it is waiting on an outage
    assert sup._roots[parent].auth_wait is False
    assert checks == [] and calls == []                                 # no check, no release, no restart


# ── 1. one restart per release ────────────────────────────────────────────

async def test_a_node_that_dies_again_after_a_release_waits_out_its_probe_delay(env):
    _src, parent = env
    calls, poke = _recorder()
    one = await _released_tree(parent, poke)
    restarts = 0
    for dt in range(62, 62 + 30):                 # 30 passes a second apart; each turn dies again
        _died_of_lapse(one)
        restarts += len((await _pass(T0 + dt, poke, verify=_valid))["poked"])
    child = sj._joins[parent].children[one]
    assert restarts == 0 and child.probes == 1 and child.pokes == 0
    assert child.last_cause == "infra" and child.since is not None      # waiting, not given up
    assert len(calls) == 1                                              # the release's restart only


async def test_every_waiting_node_still_gets_its_restart_when_they_come_due_in_later_passes(env):
    """The one restart belongs to the node, not to the pass: a node the
    running cap held back is restarted, once, when a slot frees."""
    _src, parent = env
    ids = await _tree(parent, THREE)
    for cid in ids:
        _died_of_lapse(cid)
    calls, poke = _recorder()
    await _pass(T0, poke, verify=_valid)
    out = await _pass(T0 + 61, poke, verify=_valid)
    assert sorted(out["poked"]) == sorted(ids)                          # all three, at once
    for cid in ids:
        _died_of_lapse(cid)
    for dt in (62, 63, 64, 120):
        assert (await _pass(T0 + dt, poke, verify=_valid))["poked"] == []
    assert sorted(c[0] for c in calls) == sorted(ids)


# ── 2. no release on a check that was shown not to predict the turns ──────

async def test_the_passes_do_not_release_again_a_tree_whose_restarts_died_of_the_credential(env):
    _src, parent = env
    calls, poke = _recorder()
    one = await _released_tree(parent, poke)
    _died_of_lapse(one)
    await _pass(T0 + 62, poke, verify=_valid)                           # dead of the credential again
    assert parent in sup._release_refuted
    released, restarts = 0, 0
    for dt in range(61 + 601, 61 + 601 + 10):                           # the release has run out
        _died_of_lapse(one)
        out = await _pass(T0 + dt, poke, verify=_valid)
        released += len(out.get("released") or [])
        restarts += len(out["poked"])
    assert released == 0
    assert restarts == 1                                                # its ordinary probe, ten minutes on
    assert _log_actions(parent).count("outage_resumed") == 1


async def test_a_person_can_still_release_such_a_tree(env):
    _src, parent = env
    calls, poke = _recorder()
    one = await _released_tree(parent, poke)
    _died_of_lapse(one)
    await _pass(T0 + 62, poke, verify=_valid)
    assert parent in sup._release_refuted
    res = await sup.resume_outage(parent, verify=_valid, now=T0 + 100)
    assert res["verified"] is True and res["resumed"] == [one]
    assert parent not in sup._release_refuted
    assert (await _pass(T0 + 101, poke, verify=_valid))["poked"] == [one]
    _died_of_lapse(one)
    assert (await _pass(T0 + 102, poke, verify=_valid))["poked"] == []  # once, again


async def test_a_turn_that_runs_makes_the_check_trusted_again_for_the_next_lapse(env):
    _src, parent = env
    calls, poke = _recorder()
    one = await _released_tree(parent, poke)
    _died_of_lapse(one)
    await _pass(T0 + 62, poke, verify=_valid)
    assert parent in sup._release_refuted
    _finished(one)                                                      # a later probe's turn ran
    await _pass(T0 + 700, poke, verify=_valid)
    assert parent not in sup._release_refuted
    # Hours later the credential lapses again: the tree is released when it is valid.
    _died_of_lapse(one)
    later = T0 + 5 * 3600
    await _pass(later, poke, verify=_expired)
    assert (await _pass(later + 61, poke, verify=_expired)).get("released") is None
    out = await _pass(later + 122, poke, verify=_valid)
    assert out.get("released") == [one] and out["poked"] == [one]


async def test_control_a_release_whose_restart_runs_is_not_refuted(env):
    _src, parent = env
    calls, poke = _recorder()
    one = await _released_tree(parent, poke)
    _finished(one)
    await _pass(T0 + 62, poke, verify=_valid)
    assert parent not in sup._release_refuted
    assert not sup._infra_waiting(parent)                               # nothing is waiting on the outage


# ── probes while the credential is known to be invalid ────────────────────

async def _probes_in_two_hours(parent, **kw):
    ids = await _tree(parent, THREE)
    for cid in ids:
        _died_of_lapse(cid)
    calls, poke = _recorder()
    for minute in range(0, 121):
        await _pass(T0 + 60 * minute, poke, **kw)
    return ids, calls


async def test_while_the_check_says_expired_the_tree_is_probed_by_one_turn_an_hour(env):
    _src, parent = env
    ids, calls = await _probes_in_two_hours(parent, verify=_expired)
    assert len(calls) == 2 and {c[1] for c in calls} == {"infra"}
    assert len({c[0] for c in calls}) == 2                              # the probes rotate over the nodes
    children = sj._joins[parent].children
    assert all(not children[c].failed and children[c].pokes == 0 for c in ids)


async def test_control_with_no_check_each_node_keeps_its_own_probe_schedule(env):
    _src, parent = env
    ids, calls = await _probes_in_two_hours(parent)
    assert len(calls) == 12                                             # 3 nodes x probes at 5, 15, 35, 75 min
    assert {c[0] for c in calls} == set(ids)


async def test_the_notice_says_how_often_an_expired_credential_is_probed(env):
    _src, parent = env
    (one,) = await _tree(parent, ITEMS[:1])
    _died_of_lapse(one)
    _calls, poke = _recorder()
    await _pass(T0, poke)
    (note,) = [m for m in _disk(B, parent)["messages"]
               if m.get(sup.NOTICE_FLAG) and "unreachable" in m["content"]]
    assert "tried again after 5 minutes" in note["content"]
    assert "do not count toward its restart limit" in note["content"]
    assert "only one conversation is tried per hour" in note["content"]
    assert "restarted, one time each" in note["content"]
    # A person reads this note: the supervisor's own words for these things
    # ("node", "pass", "probe", a turn that "dies of" an outage) stay out.
    body = note["content"].lower()
    for word in ("probe", "node", "per pass", "die of", "died of"):
        assert word not in body, word
