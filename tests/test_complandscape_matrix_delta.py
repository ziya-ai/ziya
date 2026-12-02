"""Delta (``--missing-only``) runs of the capability matrix, and Ziya-cell
provenance through a merge.

Why these exist.  The 2026-11-20 ledger refresh added 280 capabilities to a
555-capability space.  Stock tooling offered one way to give them competitor
cells: re-plan the whole grid (22,545 cells, of which 14,985 already had a
determination) and merge from the new run alone.  A narrower run could not
be merged at all, because ``merge`` took competitor cells only from the run
directory and ``validate-cells`` demanded the full grid.

The same merge rebuilt each Ziya cell from seven named fields, so any CL3
run erased ``corrected_by`` (the marker that stops a refresh overwriting a
CL4 score), ``prior_score`` / ``prior_status`` and ``audited_at_commit``.

Each "does not happen" assertion is paired with a control showing the path
ran: the same input without the flag behaves the old way.
"""

from __future__ import annotations

import json
import os
import sys
from datetime import date

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "scripts"))
matrix_mod = pytest.importorskip(
    "complandscape_matrix",
    reason="scripts/complandscape_matrix.py not present",
)

TODAY = date.today().isoformat()
REAL_ROOT = os.path.join(os.path.dirname(__file__), "..", ".ziya", "complandscape")
TOOLS = ("alpha", "beta")
OLD_CAPS = ("cap-0", "cap-1", "cap-2")
NEW_CAPS = ("cap-3", "cap-4")


def _comp_cell(cap, tool=None, **over):
    c = {"capability_id": cap, "status": "present", "score": 4,
         "evidence_tier": "C", "citation": "docs/x", "note": "n",
         "as_of": "2026-08-27"}
    if tool:
        c["tool"] = tool
    c.update(over)
    return c


def _matrix():
    """A merged matrix whose space was then extended by NEW_CAPS."""
    caps = [{"id": c, "name": c, "domain": "d1" if i % 2 else "d2",
             "origin": "ziya-ledger", "functional_description": "x",
             "vendor_aliases": []}
            for i, c in enumerate(OLD_CAPS + NEW_CAPS)]
    cells = [_comp_cell(c, t, note=f"old-{c}-{t}")
             for c in OLD_CAPS for t in TOOLS]
    for c in OLD_CAPS + NEW_CAPS:
        cells.append({"capability_id": c, "tool": "ziya", "status": "present",
                      "score": 3, "evidence_tier": "A", "citation": "a.py:1",
                      "note": "", "as_of": "2026-11-20"})
    return {"schema_version": "2.0", "generated": "2026-11-20",
            "domains": ["d1", "d2"], "capabilities": caps,
            "tools": ["ziya", *TOOLS], "cells": cells, "coverage": {}}


def _write_matrix(root, m):
    os.makedirs(root, exist_ok=True)
    with open(os.path.join(root, "30-matrix.json"), "w") as f:
        json.dump(m, f)


def _write_run(cells_dir, pairs):
    """One slice file per tool holding the given (cap, tool) pairs."""
    os.makedirs(cells_dir, exist_ok=True)
    for tool in TOOLS:
        rows = [_comp_cell(c, as_of=TODAY, note=f"new-{c}-{tool}")
                for c, t in pairs if t == tool]
        if not rows:
            continue
        with open(os.path.join(cells_dir, f"{tool}__all.json"), "w") as f:
            json.dump({"schema_version": "2.0", "tool": tool, "domain": "all",
                       "cells": rows}, f)


NEW_PAIRS = [(c, t) for c in NEW_CAPS for t in TOOLS]


@pytest.fixture
def world(tmp_path):
    root = str(tmp_path / "cl")
    m = _matrix()
    _write_matrix(root, m)
    return {"root": root, "cells": str(tmp_path / "run"), "matrix": m}


def _comp(m):
    return {(c["capability_id"], c["tool"]): c
            for c in m["cells"] if c["tool"] != "ziya"}


# --------------------------------------------------------------------------
# plan
# --------------------------------------------------------------------------

class TestPlanMissingOnly:
    def test_only_uncovered_pairs_are_planned(self, world):
        space = matrix_mod.load_space(world["root"])
        have = matrix_mod.existing_competitor_pairs(world["root"])
        assert len(have) == len(OLD_CAPS) * len(TOOLS)   # control: cells seen
        slices = matrix_mod.plan_slices(space, have)
        pairs = {(c, s["tool"]) for s in slices for c in s["capability_ids"]}
        assert pairs == set(NEW_PAIRS)
        assert all(s["cells"] == len(s["capability_ids"]) > 0 for s in slices)

    def test_full_plan_is_unchanged_without_have(self, world):
        space = matrix_mod.load_space(world["root"])
        full = matrix_mod.plan_slices(space)
        assert sum(s["cells"] for s in full) == 5 * 2
        assert len(full) == 2 * 2

    def test_a_fully_covered_slice_is_not_planned(self, world):
        # cap-3 is in d1, cap-4 in d2; covering cap-4 for alpha empties
        # alpha::d2 and nothing else.
        m = world["matrix"]
        m["cells"].append(_comp_cell("cap-4", "alpha"))
        _write_matrix(world["root"], m)
        space = matrix_mod.load_space(world["root"])
        slices = matrix_mod.plan_slices(
            space, matrix_mod.existing_competitor_pairs(world["root"]))
        ids = {s["slice_id"] for s in slices}
        assert "alpha::d2" not in ids
        assert {"alpha::d1", "beta::d1", "beta::d2"} == ids

    def test_cli_writes_a_missing_only_plan(self, world, capsys):
        rc = matrix_mod.main(["plan", "--root", world["root"],
                              "--missing-only", "--write"])
        assert rc == 0
        plan = json.load(open(os.path.join(world["root"], "28-cell-plan.json")))
        assert plan["mode"] == "missing-only"
        assert plan["total_cells"] == len(NEW_PAIRS)
        assert "missing-only" in capsys.readouterr().out

    def test_cli_full_plan_records_its_mode(self, world):
        assert matrix_mod.main(["plan", "--root", world["root"], "--write"]) == 0
        plan = json.load(open(os.path.join(world["root"], "28-cell-plan.json")))
        assert plan["mode"] == "full" and plan["total_cells"] == 10

    def test_nothing_to_plan_is_reported_not_crashed(self, world, capsys):
        m = world["matrix"]
        m["cells"].extend(_comp_cell(c, t) for c, t in NEW_PAIRS)
        _write_matrix(world["root"], m)
        rc = matrix_mod.main(["plan", "--root", world["root"], "--missing-only"])
        assert rc == 0
        assert "nothing to plan" in capsys.readouterr().out


# --------------------------------------------------------------------------
# validate
# --------------------------------------------------------------------------

class TestValidateMissingOnly:
    def test_a_run_covering_exactly_the_gap_validates(self, world):
        _write_run(world["cells"], NEW_PAIRS)
        res = matrix_mod.validate_cells(world["root"], world["cells"],
                                        missing_only=True)
        assert res["ok"], res["errors"]
        assert res["stats"]["expected_pairs"] == len(NEW_PAIRS)
        assert res["stats"]["cells"] == len(NEW_PAIRS)

    def test_the_same_run_fails_the_full_grid_check(self, world):
        """Control: the flag is what makes the delta run acceptable."""
        _write_run(world["cells"], NEW_PAIRS)
        res = matrix_mod.validate_cells(world["root"], world["cells"])
        assert not res["ok"]
        assert any("GRID INCOMPLETE" in e for e in res["errors"])

    def test_an_uncovered_pair_left_out_is_still_an_error(self, world):
        _write_run(world["cells"], NEW_PAIRS[:-1])
        res = matrix_mod.validate_cells(world["root"], world["cells"],
                                        missing_only=True)
        assert not res["ok"]
        assert any("GRID INCOMPLETE: 1 of 4" in e for e in res["errors"])

    def test_redetermining_a_covered_pair_is_refused(self, world):
        _write_run(world["cells"], NEW_PAIRS + [("cap-0", "alpha")])
        res = matrix_mod.validate_cells(world["root"], world["cells"],
                                        missing_only=True)
        assert not res["ok"]
        assert any("already has a cell" in e and "cap-0" in e
                   for e in res["errors"])


# --------------------------------------------------------------------------
# merge
# --------------------------------------------------------------------------

class TestMergeMissingOnly:
    def test_existing_competitor_cells_are_kept_verbatim(self, world):
        before = _comp(world["matrix"])
        _write_run(world["cells"], NEW_PAIRS)
        m = matrix_mod.merge(world["root"], world["cells"], missing_only=True)
        after = _comp(m)
        assert len(before) == 6                           # control
        for key, cell in before.items():
            assert after[key] == cell

    def test_new_cells_are_added_and_the_grid_is_complete(self, world):
        _write_run(world["cells"], NEW_PAIRS)
        m = matrix_mod.merge(world["root"], world["cells"], missing_only=True)
        after = _comp(m)
        assert set(after) == {(c, t) for c in OLD_CAPS + NEW_CAPS for t in TOOLS}
        assert after[("cap-3", "beta")]["note"] == "new-cap-3-beta"
        assert matrix_mod.check_matrix(m) == []
        assert m["coverage"]["grid"]["never_assessed"] == 0

    def test_without_the_flag_the_old_cells_are_lost(self, world):
        """Control: this is the stock behaviour the flag replaces."""
        _write_run(world["cells"], NEW_PAIRS)
        m = matrix_mod.merge(world["root"], world["cells"])
        assert set(_comp(m)) == set(NEW_PAIRS)
        assert any("grid incomplete" in p for p in matrix_mod.check_matrix(m))

    def test_a_pair_supplied_twice_blocks_the_merge(self, world):
        _write_run(world["cells"], NEW_PAIRS + [("cap-1", "beta")])
        m = matrix_mod.merge(world["root"], world["cells"], missing_only=True)
        assert any("duplicated" in p for p in matrix_mod.check_matrix(m))

    def test_cells_for_a_tool_dropped_from_the_axis_are_not_carried(self, world):
        m0 = world["matrix"]
        m0["cells"].append(_comp_cell("cap-0", "gone"))
        _write_matrix(world["root"], m0)
        _write_run(world["cells"], NEW_PAIRS)
        m = matrix_mod.merge(world["root"], world["cells"], missing_only=True)
        assert all(t != "gone" for _, t in _comp(m))
        assert matrix_mod.check_matrix(m) == []

    def test_cli_plan_validate_merge_check_round_trip(self, world):
        root = world["root"]
        assert matrix_mod.main(["plan", "--root", root, "--missing-only",
                                "--write"]) == 0
        plan = json.load(open(os.path.join(root, "28-cell-plan.json")))
        # The run writes exactly what the plan asked for.
        _write_run(world["cells"], [(c, s["tool"]) for s in plan["slices"]
                                    for c in s["capability_ids"]])
        assert matrix_mod.main(["validate-cells", world["cells"], "--root",
                                root, "--missing-only"]) == 0
        assert matrix_mod.main(["merge", world["cells"], "--root", root,
                                "--missing-only", "--write"]) == 0
        assert matrix_mod.main(["check", "--root", root]) == 0
        written = json.load(open(os.path.join(root, "30-matrix.json")))
        assert len(_comp(written)) == 10
        assert "missing-only" in written["generated_from"]
        # A second delta plan now finds nothing left.
        assert matrix_mod.plan_slices(
            matrix_mod.load_space(root),
            matrix_mod.existing_competitor_pairs(root)) == []


# --------------------------------------------------------------------------
# Ziya-cell provenance
# --------------------------------------------------------------------------

PROVENANCE = {"corrected_by": "CL4", "corrected": True, "prior_score": 2,
              "prior_status": "present", "audited_at_commit": "ef9a836d"}


class TestZiyaProvenanceSurvivesMerge:
    def _merged(self, world, missing_only):
        m0 = world["matrix"]
        z = next(c for c in m0["cells"]
                 if c["tool"] == "ziya" and c["capability_id"] == "cap-1")
        z.update(PROVENANCE)
        _write_matrix(world["root"], m0)
        pairs = NEW_PAIRS if missing_only else [
            (c, t) for c in OLD_CAPS + NEW_CAPS for t in TOOLS]
        _write_run(world["cells"], pairs)
        m = matrix_mod.merge(world["root"], world["cells"],
                             missing_only=missing_only)
        assert matrix_mod.check_matrix(m) == []
        return {c["capability_id"]: c for c in m["cells"] if c["tool"] == "ziya"}

    @pytest.mark.parametrize("missing_only", [False, True])
    def test_provenance_fields_are_carried(self, world, missing_only):
        z = self._merged(world, missing_only)
        for k, v in PROVENANCE.items():
            assert z["cap-1"][k] == v, k
        assert z["cap-1"]["score"] == 3 and z["cap-1"]["status"] == "present"

    def test_cells_without_provenance_gain_none(self, world):
        z = self._merged(world, True)
        assert not set(PROVENANCE) & set(z["cap-0"])
        assert len(z) == 5

    def test_normalisation_still_wins_over_a_stale_status(self, world):
        # A tierless zero is a placeholder whatever status the old cell
        # carried; carrying extra fields must not carry that status through.
        m0 = world["matrix"]
        z = next(c for c in m0["cells"]
                 if c["tool"] == "ziya" and c["capability_id"] == "cap-2")
        z.update(score=0, evidence_tier=None, status="absent")
        _write_matrix(world["root"], m0)
        _write_run(world["cells"], NEW_PAIRS)
        m = matrix_mod.merge(world["root"], world["cells"], missing_only=True)
        cell = next(c for c in m["cells"]
                    if c["tool"] == "ziya" and c["capability_id"] == "cap-2")
        assert cell["status"] == "unresolved" and cell["score"] is None


# --------------------------------------------------------------------------
# the real corpus
# --------------------------------------------------------------------------

class TestAgainstTheRealCorpus:
    def test_missing_only_plan_is_exactly_the_uncovered_grid(self):
        path = os.path.join(REAL_ROOT, "30-matrix.json")
        if not os.path.exists(path):
            pytest.skip("matrix not present")
        space = matrix_mod.load_space(REAL_ROOT)
        have = matrix_mod.existing_competitor_pairs(REAL_ROOT)
        assert have, "the real matrix carries no competitor cells"
        tools = matrix_mod.competitor_tools(space)
        expected = {(c["id"], t) for c in space["capabilities"] for t in tools}
        slices = matrix_mod.plan_slices(space, have)
        planned = [(c, s["tool"]) for s in slices for c in s["capability_ids"]]
        assert len(planned) == len(set(planned))
        assert set(planned) == expected - have

    def test_real_ziya_cells_keep_every_field_through_the_carry(self):
        path = os.path.join(REAL_ROOT, "30-matrix.json")
        if not os.path.exists(path):
            pytest.skip("matrix not present")
        space = matrix_mod.load_space(REAL_ROOT)
        before = {c["capability_id"]: c
                  for c in json.load(open(path))["cells"] if c["tool"] == "ziya"}
        after = {c["capability_id"]: c
                 for c in matrix_mod._ziya_cells(REAL_ROOT, space)}
        marked = [i for i, c in before.items() if c.get("corrected_by")]
        if not marked:
            pytest.skip("no CL4-marked Ziya cells in this matrix")
        for i in marked:
            assert after[i].get("corrected_by") == before[i]["corrected_by"]
        for i, c in before.items():
            assert set(c) <= set(after[i]), i
