"""Operator-local sweep card regressions: real emit, templating and gather seams.

Resolve the same saved card as the CLI before conftest redirects ZIYA_HOME.
No git mutation, release execution, or deck writes happen in these tests.
"""
import copy
import json
from pathlib import Path

import pytest

from app.models.task_card import Block
from app.utils import output_contracts as oc
from tests.test_gather_contract_seam import _run, _Fake


@pytest.fixture(scope="module")
def blocks():
    from app.cli_card_runner import resolve_card
    from tests.sweep_task_source import deck_plugins
    # Plugins only for the read: left registered, they turn on encryption at
    # rest for every later test in the session (see deck_plugins).
    with deck_plugins():
        card, _ = resolve_card(str(Path(__file__).resolve().parents[1]), "sweep")
    if card is None:
        pytest.skip("operator-local sweep card absent")
    found = {}

    def visit(b):
        found[b.id] = b.model_dump(by_alias=True)
        for child in b.body:
            visit(child)

    visit(card.root)
    return found


def schema(blocks, bid, name):
    contract = next(c for c in blocks[bid]["output_contract"] if c["name"] == name)
    schemas = oc.SchemaSet.resolve([contract["schema"]])
    return schemas.compile(schemas.id_for(contract["schema"]))


def batch():
    # Use the real producer, not a separately invented batch representation.
    # P3a runs it with --shared-open-entries, so a batch carries no copy of
    # the open entries (run cli-2a99ceb80596: 132 entries x 14 batches made
    # a 400 KB payload the model retyped and invented paths in).
    from tests.test_release_plan_batches import rp
    return rp.build_batches(["src/changed.py"], set(), open_entries=None, untracked=[])[0]


OPEN = [{"entry_id": "open-entry", "title": "Open."}]


@pytest.mark.parametrize("missing", ["open_entries", "facts"])
def test_producer_rejects_lost_batch_metadata(blocks, missing):
    compiled = schema(blocks, "b-90ae51f1", "unclaimed")
    value = {"batches": [batch()], "open_entries": []}
    assert oc.validate_instance(compiled, value).ok  # [] is legitimate, absent is not
    if missing == "open_entries":
        del value["open_entries"]
    else:
        del value["batches"][0][missing]
    assert not oc.validate_instance(compiled, value).ok


def test_producer_emits_the_script_file_not_retyped_data(blocks):
    instr = blocks["b-90ae51f1"]["instructions"]
    assert "--shared-open-entries > .ziya/sweep/unclaimed.json" in instr
    assert 'data_file=".ziya/sweep/unclaimed.json"' in instr
    assert (blocks["b-90ae51f1"]["scope"]["shell_timeout_secs"] or 0) >= 120, \
        "the batching script takes about a minute; the 30 s default killed it"
    assert '{{sibling("b-90ae51f1").outputs.unclaimed.open_entries}}' in \
        blocks["b-4d185298"]["instructions"]
    assert "{{item.open_entries}}" not in blocks["b-4d185298"]["instructions"]


def test_worker_output_and_loop_completeness_are_required(blocks):
    worker = blocks["b-4d185298"]
    loop = blocks["b-779d57d0"]
    assert worker["output_contract"]
    assert loop["required"] and loop["repeat_require_complete"]
    assert loop["repeat_item_key"] == "id"
    assert loop["gather_contract"][0]["per"] == "iteration"
    for bid in ("b-90ae51f1", "b-4d185298"):
        assert "emit_artifact" in blocks[bid]["scope"]["tools"]


def verdict(b):
    return {"batch_id": b["id"], "paths": b["paths"],
            "verdicts": [{"path": b["paths"][0], "disposition": "new_entry",
                          "draft_entry": "Fix the changed behavior.", "category": "Fixed",
                          "reason": "Current diff implements the fix."}]}


def test_worker_rejects_null_assign_and_incomplete_draft(blocks):
    compiled = schema(blocks, "b-4d185298", "triage_verdicts")
    good = verdict(batch())
    assert oc.validate_instance(compiled, good).ok
    bad = copy.deepcopy(good)
    bad["verdicts"][0] = {"path": "src/changed.py", "disposition": "assign",
                           "entry_id": None, "reason": "placeholder"}
    assert not oc.validate_instance(compiled, bad).ok
    del good["verdicts"][0]["draft_entry"]
    assert not oc.validate_instance(compiled, good).ok


@pytest.mark.parametrize("silent_worker,legacy_optional", [(False, False), (True, False), (True, True)])
def test_real_batch_emit_fanout_gather_gates_downstream(blocks, tmp_path, silent_worker, legacy_optional):
    root = copy.deepcopy(blocks["b-4673d1f7"])
    root["body"][0]["instructions"] = "produce batches"
    root["body"][1]["body"][0]["instructions"] = (
        'OE={{sibling("b-90ae51f1").outputs.unclaimed.open_entries}}\nclassify {{item}}')
    root["body"].append({"block_type": "task", "id": "downstream",
                          "name": "downstream", "instructions": "downstream plan"})
    if legacy_optional:
        # Reproduce the old definition in memory only; never weaken the saved card.
        loop = root["body"][1]
        loop["required"] = False
        loop["repeat_require_complete"] = False
        loop["gather_contract"] = None
        loop["body"][0]["output_contract"] = None
    b = batch()

    def behave(instr, path, nth):
        if instr == "produce batches":
            return [{"name": "unclaimed", "part_type": "data",
                     "data": {"batches": [b], "open_entries": OPEN}}]
        if "classify " in instr:
            delivered = json.loads(instr.split("classify ", 1)[1])
            assert delivered == b  # real artifact -> for_each -> worker template
            # The shared list reaches each worker through sibling(), not the item.
            assert json.loads(instr.split("OE=", 1)[1].split("\n", 1)[0]) == OPEN
            return [] if silent_worker else [{"name": "triage_verdicts", "part_type": "data",
                                               "data": verdict(delivered)}]
        return []

    art = _run(Block.model_validate(root), tmp_path, behave)
    assert any("classify " in c[0] for c in _Fake.calls), json.dumps({
        "decisions": art.decisions, "summary": art.summary,
        "calls": [c[0] for c in _Fake.calls], "replies": _Fake.replies}, indent=2)
    expected_failure = silent_worker and not legacy_optional
    assert art.failed == expected_failure, art.decisions
    assert any("downstream plan" in c[0] for c in _Fake.calls) == (not expected_failure)


def test_plan_rejects_ignored_verdict_and_empty_actionable_roster(blocks):
    compiled = schema(blocks, "b-fcbcdbb7", "commit_plan")
    valid = {"status": "ready", "gate": {"passed": True}, "deferred": [], "reserved": [],
             "already_committed_entries": ["old"],
             "groups": [{"entry_id": "new:fix", "entry_ids": ["new:fix"], "subject": "fix: behavior",
                         "files": ["src/changed.py"], "patches": [], "mode": "whole"}],
             "triage_audit": {"sources": ["batch-a.json"], "ignored_valid_paths": [],
                              "actionable_paths": ["src/changed.py"], "records": [
                                  {"path": "src/changed.py", "source": "batch-a.json",
                                   "state": "grouped", "group_id": "new:fix", "reason": "current draft"}]}}
    assert oc.validate_instance(compiled, valid).ok
    bad = copy.deepcopy(valid)
    bad["groups"] = []
    assert not oc.validate_instance(compiled, bad).ok
    bad = copy.deepcopy(valid)
    bad["triage_audit"]["ignored_valid_paths"] = ["src/changed.py"]
    assert not oc.validate_instance(compiled, bad).ok
    # Genuine completed resume remains valid.
    valid["groups"] = []
    valid["triage_audit"]["actionable_paths"] = []
    valid["triage_audit"]["records"] = []
    assert oc.validate_instance(compiled, valid).ok


def test_scope_rules_account_for_test_discovery_and_comment_mentions(blocks):
    rules = blocks["b-c71022a7"]["state_context"]
    assert "pytest" in rules and "Jest" in rules
    assert "comment" in rules and "discovery" in rules
    planner = blocks["b-fcbcdbb7"]["instructions"]
    assert "build_commit_plan_p4_20261202.py" in planner
    assert "ignored_valid_paths" in planner
    assert "missing" in planner and "stale" in planner and "invalid" in planner
