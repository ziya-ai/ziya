"""After a credential lapse the waiting nodes of a supervised tree come back
together, when the credential is valid again, not each at its own probe time
(app/utils/spawn_supervisor.py: ``_release``, ``resume_outage``).

Reported 2026-12-01: two children of an unattended tree died of an expired
credential.  It was renewed at 22:57:11.  One child's probe happened to be
due 36 s later; the other waited out the rest of a ten-minute probe delay,
although the first probe had already shown the service was back, and the
person, seeing nothing move, typed "poke your children" into the root.
After a long lapse the delay is an hour per node.

Pinned on the pass's result, the records, the tool and the route.  Same
harness as tests/test_spawn_supervisor.py.
"""
import inspect

import pytest

from app.utils import chat_spawn as sp
from app.utils import spawn_join as sj
from app.utils import spawn_supervisor as sup

from tests.test_chat_spawn import ITEMS, _ask, spawn, starter  # noqa: F401
from tests.test_server_turn import (  # noqa: F401 -- env is a fixture
    B, DONE, _disk, _write, env, sse, text, wait_done,
)
from tests.test_spawn_supervisor import T0, _log_actions, _recorder, _tree, _wake
from tests.test_spawn_supervisor_credential_lapse import _died_of_lapse

THREE = ITEMS + [{"title": "Direction three", "instruction": "Pursue direction three."}]
NETWORK = "EndpointConnectionError: Could not connect to the endpoint URL"


@pytest.fixture(autouse=True)
def _clean(monkeypatch):
    monkeypatch.delenv("ZIYA_SPAWN_SUPERVISOR", raising=False)
    sp._reset_for_tests()
    yield
    sp._reset_for_tests()


def _verifier(answers):
    """A credential check that gives ``answers`` in turn (the last repeats)."""
    calls = []

    async def verify():
        calls.append(1)
        ok = answers[min(len(calls), len(answers)) - 1]
        return ok, "Authenticated as arn:test" if ok else "Midway credentials have expired"
    return calls, verify


async def _pass(now, poke, **kw):
    return await sup.run_pass(now=now, wake=_wake, poke=poke, judge=sup.no_judge, **kw)


async def _lapsed_tree(parent):
    ids = await _tree(parent, THREE)
    for cid in ids:
        _died_of_lapse(cid)
    return ids


async def test_every_waiting_node_is_restarted_in_the_pass_that_finds_the_credential_valid(env):
    _src, parent = env
    ids = await _lapsed_tree(parent)
    calls, poke = _recorder()
    checks, verify = _verifier([False, True])
    await _pass(T0, poke, verify=verify)                    # the deaths are seen
    assert sup._roots[parent].auth_wait is True
    out = await _pass(T0 + 60, poke, verify=verify)         # still expired
    assert out["poked"] == [] and calls == [] and len(checks) == 1
    out = await _pass(T0 + 120, poke, verify=verify)        # renewed
    assert sorted(out["poked"]) == sorted(ids), out
    assert sorted(out["released"]) == sorted(ids)
    assert {c[1] for c in calls} == {"infra"}
    children = sj._joins[parent].children
    assert all(children[c].pokes == 0 and children[c].probes == 1 for c in ids)
    assert sup._roots[parent].retried == 0
    assert _log_actions(parent).count("outage_resumed") == 1


async def test_a_pass_given_no_check_keeps_the_probe_schedule(env):
    """Control: the same passes without ``verify`` restart nothing, so the
    restarts above are the check's doing."""
    _src, parent = env
    await _lapsed_tree(parent)
    calls, poke = _recorder()
    for dt in (0, 60, 120):
        out = await _pass(T0 + dt, poke)
        assert out["poked"] == [] and "released" not in out
    assert calls == []


async def test_the_credential_is_checked_at_most_once_a_minute(env):
    _src, parent = env
    await _lapsed_tree(parent)
    _calls, poke = _recorder()
    checks, verify = _verifier([False])
    await _pass(T0, poke, verify=verify)                    # the deaths are seen
    for dt in (10, 20, 69):
        await _pass(T0 + dt, poke, verify=verify)
    assert len(checks) == 1                                 # at T0 + 10
    await _pass(T0 + 71, poke, verify=verify)
    assert len(checks) == 2


async def test_a_network_outage_is_not_a_credential_wait(env):
    _src, parent = env
    (one,) = await _tree(parent, ITEMS[:1])
    raw = _disk(B, one)
    raw["messages"].append({"id": "a-net", "role": "assistant", "content": "x",
                            "turnStatus": "error", "turnError": NETWORK, "timestamp": 1})
    _write(B, one, raw)
    calls, poke = _recorder()
    checks, verify = _verifier([True])
    await _pass(T0, poke, verify=verify)
    await _pass(T0 + 120, poke, verify=verify)
    assert sj._joins[parent].children[one].last_cause == "infra"     # the path ran
    assert sup._roots[parent].auth_wait is False and checks == [] and calls == []


async def test_asked_while_still_expired_changes_nothing_and_says_so(env):
    _src, parent = env
    ids = await _lapsed_tree(parent)
    calls, poke = _recorder()
    await _pass(T0, poke)
    _checks, verify = _verifier([False])
    res = await sup.resume_outage(ids[0], verify=verify, caller="user", now=T0 + 30)
    assert res["verified"] is False and res["resumed"] == [] and res["waiting"] == 3
    assert "mwinit" in res["message"]
    assert (await _pass(T0 + 60, poke))["poked"] == [] and calls == []
    assert "outage_resume_refused" in _log_actions(parent)
    assert "outage_resumed" not in _log_actions(parent)


async def test_asked_once_renewed_every_waiting_node_is_restarted_by_the_next_pass(env):
    _src, parent = env
    ids = await _lapsed_tree(parent)
    calls, poke = _recorder()
    await _pass(T0, poke)
    _checks, verify = _verifier([True])
    res = await sup.resume_outage(parent, verify=verify, caller="user", now=T0 + 30)
    assert res["verified"] is True and sorted(res["resumed"]) == sorted(ids)
    out = await _pass(T0 + 31, poke)                         # no check in this pass
    assert sorted(out["poked"]) == sorted(ids)
    assert sorted(c[0] for c in calls) == sorted(ids)


async def test_nothing_waiting_makes_no_check_and_an_unknown_conversation_is_refused(env):
    _src, parent = env
    await _tree(parent)
    checks, verify = _verifier([True])
    res = await sup.resume_outage(None, verify=verify)
    assert res["verified"] is None and res["resumed"] == [] and checks == []
    with pytest.raises(sup.ResumeError):
        await sup.resume_outage("no-such-conversation", verify=verify)


async def test_the_outage_notice_carries_the_action_and_names_the_tool(env):
    _src, parent = env
    await _lapsed_tree(parent)
    _calls, poke = _recorder()
    await _pass(T0, poke)
    notes = [m for m in _disk(B, parent)["messages"]
             if m.get(sup.NOTICE_FLAG) and "unreachable" in m["content"]]
    assert len(notes) == 1
    assert notes[0]["peerPost"]["action"] == {"kind": "resume_outage", "rootId": parent}
    assert 'chat_supervise(action="resume")' in notes[0]["content"]
    # A join notice has no action.
    mid = sj._write_notice(parent, "[Ziya: child conversations]\nx")
    plain = next(m for m in _disk(B, parent)["messages"] if m["id"] == mid)
    assert "action" not in plain["peerPost"]


async def test_resume_through_the_tool_and_the_route(env, monkeypatch):
    from fastapi import HTTPException
    from app.api import chats as chats_api
    from app.mcp.tools.chat_supervise_tool import ChatSuperviseTool
    _src, parent = env
    ids = await _lapsed_tree(parent)
    _calls, poke = _recorder()
    await _pass(T0, poke)
    answers = [False]

    async def verify():
        return answers[0], "checked"
    monkeypatch.setattr(sup, "_default_verify", verify)
    res = await ChatSuperviseTool().execute(action="resume", chat_id=ids[1])
    assert res["verified"] is False and res["waiting"] == 3
    answers[0] = True
    res = await chats_api.resume_outage_endpoint(ids[1])
    assert res["verified"] is True and sorted(res["resumed"]) == sorted(ids)
    with pytest.raises(HTTPException) as exc:
        await chats_api.resume_outage_endpoint("no-such-conversation")
    assert exc.value.status_code == 404
    bad = await ChatSuperviseTool().execute(action="resume", chat_id="no-such-conversation")
    assert bad["error"] is True


async def test_the_wait_survives_the_server(env):
    _src, parent = env
    await _lapsed_tree(parent)
    _calls, poke = _recorder()
    await _pass(T0, poke)
    state = sup._serialize(parent)
    assert state["rootState"]["authWait"] is True
    sup._roots.clear()
    sj._joins.clear()
    sup._restore(state)
    assert sup._roots[parent].auth_wait is True and len(sup._infra_waiting(parent)) == 3


async def test_the_default_check_asks_the_auth_provider_and_never_overlaps(monkeypatch):
    import threading
    import app.plugins as plugins

    class Provider:
        def check_credentials(self, profile_name=None, region=None):
            return True, "Authenticated as arn:test"
    monkeypatch.setattr(plugins, "get_active_auth_provider", lambda: Provider())
    assert await sup._default_verify() == (True, "Authenticated as arn:test")

    gate, started = threading.Event(), []

    def hangs():
        started.append(1)
        gate.wait(5)
        return True, "late"
    monkeypatch.setattr(sup, "_verify_sync", hangs)
    monkeypatch.setattr(sup, "AUTH_CHECK_TIMEOUT_S", 0.05)
    ok, why = await sup._default_verify()
    assert ok is False and "did not answer" in why
    ok, why = await sup._default_verify()                   # the first is still out
    assert ok is False and "previous" in why and len(started) == 1
    gate.set()
    await sup._verify_fut
    assert (await sup._default_verify())[0] is True and len(started) == 2


def test_the_passes_the_server_runs_give_the_check():
    for fn in (sup._sweep, sup._requested):
        assert "run_pass(verify=_default_verify)" in inspect.getsource(fn), fn.__name__
