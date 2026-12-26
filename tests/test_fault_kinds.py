"""One vocabulary of outage kinds and one probe schedule (app/utils/fault_kinds.py).

Between 2026-12-05 and 12-26, 31 of 31 scheduled runs held on an expired
credential were continued automatically and 0 of 7 held on a dropped
network: ``connection_error`` was not among the scheduler's resumable
holds.  And an outage classified by ``infra_errors.infra_kind`` reached the
task system as ``throttling`` or ``timeout``, names neither the fan-out
gate nor the scheduler knew.
"""
import asyncio

import pytest

from app.agents import task_scheduler as ts
from app.agents.task_executor import TaskInfraError
from app.utils import fault_kinds as fk
from app.utils import infra_gate, memory_pause, spawn_supervisor

from tests.test_scheduler_held_fire_resume import Cred, _held, _ticker, env  # noqa: F401


@pytest.mark.parametrize("raw, want", [
    ("throttling", "throttling_error"), ("timeout", "connection_error"),
    ("connection_error", "connection_error"), ("authentication_error", "authentication_error"),
    ("scope_unsigned", "scope_unsigned"), ("", ""), (None, ""),
])
def test_the_classifiers_names_become_the_task_systems(raw, want):
    assert fk.canonical_kind(raw) == want


def test_an_outage_re_raised_as_a_task_fault_carries_the_task_systems_name():
    from app.utils.infra_errors import ServiceInfraError

    class ThrottlingException(Exception):
        pass

    svc = ServiceInfraError(ThrottlingException("Too many tokens, please wait"))
    assert svc.infra_kind == "throttling"                         # the classifier's own name
    err = TaskInfraError(f"judge unreachable: {svc}", infra_kind=svc.infra_kind)  # as until_evaluator
    assert err.infra_kind == "throttling_error"
    assert err.infra_kind in infra_gate.PROPORTIONAL_GATE_KINDS   # the gate knows it now
    assert TaskInfraError("x", infra_kind="scope_unsigned").infra_kind == "scope_unsigned"


def test_the_gate_and_the_scheduler_use_the_one_list():
    gating = infra_gate.IMMEDIATE_GATE_KINDS | infra_gate.PROPORTIONAL_GATE_KINDS
    assert gating == fk.OUTAGE_KINDS - {fk.SERVER_RESTART}
    assert ts.RESUMABLE_HOLDS == fk.OUTAGE_KINDS


@pytest.mark.parametrize("reason", ["connection_error", "timeout", "throttling"])
def test_a_fire_held_on_a_dropped_network_is_continued(env, reason):
    target, storage = env
    cred, executed = Cred(), []
    cred.ok = True
    run, now = _held(target, storage, reason=reason)
    asyncio.run(_ticker(target, cred, executed)(now))
    assert len(executed) == 1
    assert storage.get(executed[0]).parent_run_id == run.id


def test_control_a_hold_a_person_caused_is_not_continued(env):
    target, storage = env
    cred, executed = Cred(), []
    cred.ok = True
    _held(target, storage, reason="user_abort")
    asyncio.run(_ticker(target, cred, executed)(int(__import__("time").time() * 1000)))
    assert executed == []


def test_one_probe_schedule():
    waits = [fk.probe_wait_s(n) for n in range(6)]
    assert waits == [300, 600, 1200, 2400, 3600, 3600]
    assert [spawn_supervisor.probe_wait_s(n) for n in range(6)] == waits
    assert [memory_pause.probe_wait_s({"repeat_count": n}) for n in range(6)] == waits
    assert memory_pause.probe_wait_s(None) == 300
