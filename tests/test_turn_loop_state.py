"""TurnState's declarations match what the phases do
(app/agents/turn_loop/state.py).

The state is declared in four groups by how long a value lives.  These
tests read the phase modules' syntax trees, so a field added by a phase and
not declared, a "set once" field rebound later, or a per-iteration field
that stops being reset fails here.
"""
import ast
from pathlib import Path

import pytest

from app.agents.turn_loop import state as S

PKG = Path(__file__).resolve().parents[1] / "app" / "agents" / "turn_loop"
GROUPS = (S.TurnArguments, S.TurnSetup, S.TurnCarried, S.IterationState)
# Phases the loop calls unconditionally at the top of every iteration.
ITERATION_RESETTERS = {"iteration_head", "prepare_stream"}


def _declared(cls):
    return set(cls.__dict__.get("__annotations__", {}))


def _assignments():
    """{field: {function: assigned_unconditionally_at_its_top_level}} for
    every ``turn.<field>`` store in the package.

    A helper a phase calls from the same module (``begin_turn`` calls
    ``init_budgets``) has its stores counted as the phase's: unconditional
    when the store is at the helper's top level and the call is at the
    phase's."""
    fns, calls = {}, {}            # name -> (node, module); helper -> [(caller, top)]
    for path in sorted(PKG.glob("*.py")):
        tree = ast.parse(path.read_text(encoding="utf-8"))
        for fn in tree.body:
            if isinstance(fn, ast.AsyncFunctionDef) or (
                    isinstance(fn, ast.FunctionDef)
                    and [x.arg for x in fn.args.args][:2] == ["executor", "turn"]):
                fns[fn.name] = (fn, path.name)
    for name, (fn, mod) in fns.items():
        top_calls = set()
        for st in fn.body:
            for m in ast.walk(st):
                if isinstance(m, ast.Call) and isinstance(m.func, ast.Name):
                    if st is m or (isinstance(st, ast.Expr) and st.value in (m, getattr(m, "_p", None))) \
                            or (isinstance(st, ast.Expr) and isinstance(st.value, ast.Await) and st.value.value is m) \
                            or (isinstance(st, ast.AsyncFor) and st.iter is m):
                        top_calls.add(m.func.id)
        for m in ast.walk(fn):
            if isinstance(m, ast.Call) and isinstance(m.func, ast.Name) and m.func.id in fns \
                    and fns[m.func.id][1] == mod and m.func.id != name:
                calls.setdefault(m.func.id, []).append((name, m.func.id in top_calls))
    helpers = {h: c[0] for h, c in calls.items() if len(c) == 1}

    def root(name, top=True):
        while name in helpers:
            name, t = helpers[name]
            top = top and t
        return name, top

    out = {}
    for name, (fn, _mod) in fns.items():
        top = set()
        for st in fn.body:
            if isinstance(st, (ast.Assign, ast.AnnAssign)):
                for tg in (st.targets if isinstance(st, ast.Assign) else [st.target]):
                    top |= {m.attr for m in ast.walk(tg) if _is_field(m)}
        owner, owner_top = root(name)
        for n in ast.walk(fn):
            if _is_field(n) and isinstance(n.ctx, ast.Store):
                out.setdefault(n.attr, {})
                out[n.attr][owner] = out[n.attr].get(owner, False) or (n.attr in top and owner_top)
    return out


def _is_field(node):
    return (isinstance(node, ast.Attribute) and isinstance(node.value, ast.Name)
            and node.value.id == "turn")


ASSIGNED = _assignments()


def test_every_field_a_phase_sets_is_declared_and_every_declared_field_is_set():
    declared = set().union(*map(_declared, GROUPS))
    assigned = set(ASSIGNED) - {"flow"}
    assert len(assigned) > 90                       # control: the scan found the phases' stores
    assert assigned - declared == set(), "set by a phase, not declared in state.py"
    assert declared - assigned == set(), "declared in state.py, set by no phase"


def test_no_field_is_declared_in_two_groups():
    names = [n for g in GROUPS for n in _declared(g)]
    assert len(names) == len(set(names))


def test_arguments_are_set_by_run_turn_only():
    for name in _declared(S.TurnArguments):
        assert set(ASSIGNED[name]) == {"run_turn"}, name


def test_setup_fields_are_bound_once_by_begin_turn():
    for name in _declared(S.TurnSetup):
        assert set(ASSIGNED[name]) == {"begin_turn"}, name


def test_carried_fields_start_in_begin_turn_and_change_later():
    for name in _declared(S.TurnCarried):
        setters = set(ASSIGNED[name])
        assert "begin_turn" in setters and len(setters) > 1, name


def test_iteration_fields_are_reset_unconditionally_every_iteration():
    """Nothing in IterationState can hold last iteration's value past the
    top of the next one."""
    exceptions = {
        "iteration": "the loop variable",
        "_refused_mid_output": "set unconditionally by run_pending_tools, which reads it first",
    }
    for name in _declared(S.IterationState) - set(exceptions):
        resets = {fn for fn, at_top in ASSIGNED[name].items() if at_top} & ITERATION_RESETTERS
        assert resets, f"{name} is not reset at the top of iteration_head or prepare_stream"
    assert ASSIGNED["_refused_mid_output"].get("run_pending_tools") is True
    assert set(ASSIGNED["iteration"]) == {"run_turn"}
    # None of the per-iteration fields starts in begin_turn (those are TurnCarried).
    assert not [n for n in _declared(S.IterationState) if "begin_turn" in ASSIGNED[n]]


def test_imported_names_are_not_state():
    """A class, function or module is imported by the module that uses it."""
    for name in ("ErrorEvent", "TextDelta", "StreamEnd", "StoppableStream",
                 "delivered_feedback_ids", "_apply_ledger", "_dw_relay"):
        assert name not in ASSIGNED, name


def test_an_unset_field_reads_as_an_unbound_local():
    turn = S.TurnState()
    assert turn.flow is None
    with pytest.raises(NameError):                  # what ``end_turn`` relies on
        turn.deferred_feedback_messages
    turn.deferred_feedback_messages = ["x"]
    assert turn.deferred_feedback_messages == ["x"]
    # Declarations give a field no value, on the class or the instance.
    for group in GROUPS:
        for name in _declared(group):
            assert name not in vars(group), name
