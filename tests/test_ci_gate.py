"""
scripts/ci_gate.py decides whether a test run may pass given the failures
that are already known (tests/known_failures.txt).  The gate is the only
thing between a red suite and a release, so each way it could wrongly say
"ok" has a test: a new failure, an errored collection, an empty run, and
(with --strict) a fixed test left in the list.  Each is paired with the run
that must pass.

The junit used is what pytest itself writes for a small real run, so the id
format is the one the gate will meet.
"""
import subprocess
import sys
from pathlib import Path

import pytest

GATE = Path(__file__).resolve().parents[1] / "scripts" / "ci_gate.py"

SUITE = '''
import pytest

def test_ok():
    assert True

def test_bad():
    assert False

@pytest.mark.parametrize("n", [1, 2])
def test_param(n):
    assert n == 1

@pytest.mark.skip(reason="x")
def test_skipped():
    pass

class TestGroup:
    def test_in_class_bad(self):
        raise RuntimeError("boom")
'''
BAD = "test_sample::test_bad"
PARAM = "test_sample::test_param[2]"
IN_CLASS = "test_sample.TestGroup::test_in_class_bad"
ALL_FAILING = [BAD, PARAM, IN_CLASS]


@pytest.fixture(scope="module")
def junit(tmp_path_factory):
    d = tmp_path_factory.mktemp("gate")
    (d / "test_sample.py").write_text(SUITE)
    out = d / "junit.xml"
    subprocess.run([sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider", "-p", "no:randomly",
                    "-o", "addopts=", f"--junitxml={out}", "test_sample.py"],
                   cwd=d, capture_output=True, text=True)
    assert out.is_file()
    return out


def _gate(*args):
    r = subprocess.run([sys.executable, str(GATE), *map(str, args)], capture_output=True, text=True)
    return r.returncode, r.stdout + r.stderr


def _baseline(tmp_path, ids, header="# known failures\n"):
    p = tmp_path / "known.txt"
    p.write_text(header + "".join(f"{i}\n" for i in ids))
    return p


def test_every_failure_listed_passes(junit, tmp_path):
    rc, out = _gate("check", "--junit", junit, "--baseline", _baseline(tmp_path, ALL_FAILING))
    assert rc == 0, out
    assert "no new failures" in out


@pytest.mark.parametrize("missing", ALL_FAILING)
def test_a_failure_the_baseline_does_not_list_fails_the_gate(junit, tmp_path, missing):
    rc, out = _gate("check", "--junit", junit, "--baseline",
                    _baseline(tmp_path, [i for i in ALL_FAILING if i != missing]))
    assert rc == 1
    assert missing in out and "NEW failures" in out


def test_no_baseline_file_means_every_failure_is_new(junit, tmp_path):
    rc, out = _gate("check", "--junit", junit, "--baseline", tmp_path / "absent.txt")
    assert rc == 1 and all(i in out for i in ALL_FAILING)


def test_a_fixed_test_left_in_the_list_is_reported_and_fails_only_when_strict(junit, tmp_path):
    b = _baseline(tmp_path, ALL_FAILING + ["test_sample::test_ok"])
    rc, out = _gate("check", "--junit", junit, "--baseline", b)
    assert rc == 0 and "now passing" in out and "test_sample::test_ok" in out
    rc, out = _gate("check", "--junit", junit, "--baseline", b, "--strict")
    assert rc == 1
    # control: strict passes when nothing listed has been fixed
    rc, _ = _gate("check", "--junit", junit, "--baseline", _baseline(tmp_path, ALL_FAILING), "--strict")
    assert rc == 0


def test_a_listed_test_that_did_not_run_never_fails_the_gate(junit, tmp_path):
    b = _baseline(tmp_path, ALL_FAILING + ["test_sample::test_skipped", "test_gone::test_removed"])
    rc, out = _gate("check", "--junit", junit, "--baseline", b, "--strict")
    assert rc == 0, out
    assert "not run here" in out


def test_a_run_that_collected_nothing_does_not_pass(tmp_path):
    empty = tmp_path / "empty.xml"
    empty.write_text('<?xml version="1.0"?><testsuites><testsuite name="pytest" tests="0"/></testsuites>')
    rc, out = _gate("check", "--junit", empty, "--baseline", _baseline(tmp_path, []))
    assert rc == 1 and "no test" in out


def test_a_collection_error_is_a_failure(tmp_path):
    d = tmp_path / "proj"
    d.mkdir()
    (d / "test_broken.py").write_text("import a_module_that_does_not_exist\n\ndef test_x():\n    pass\n")
    (d / "test_fine.py").write_text("def test_y():\n    pass\n")
    out = d / "junit.xml"
    subprocess.run([sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider", "-o", "addopts=",
                    "--continue-on-collection-errors", f"--junitxml={out}"], cwd=d, capture_output=True)
    rc, text = _gate("check", "--junit", out, "--baseline", _baseline(tmp_path, []))
    assert rc == 1 and "test_broken" in text


def test_a_test_that_fails_in_any_shard_is_failed(junit, tmp_path):
    other = tmp_path / "shard2.xml"
    other.write_text('<testsuites><testsuite><testcase classname="test_sample" name="test_ok">'
                     '<failure message="x"/></testcase></testsuite></testsuites>')
    for order in ([junit, other], [other, junit]):
        rc, out = _gate("check", "--junit", *order, "--baseline", _baseline(tmp_path, ALL_FAILING))
        assert rc == 1 and "test_sample::test_ok" in out


def _jest(tmp_path, suites):
    import json
    p = tmp_path / "jest.json"
    p.write_text(json.dumps({"numTotalTests": 3, "testResults": suites}))
    return p


JEST_SUITES = [
    {"name": "/home/runner/work/ziya/frontend/src/utils/__tests__/a.test.ts", "status": "failed",
     "assertionResults": [{"fullName": "a adds", "status": "passed"},
                          {"fullName": "a subtracts", "status": "failed"},
                          {"fullName": "a later", "status": "pending"}]},
    # A suite that could not run at all (import error): no assertion results.
    {"name": "/home/runner/work/ziya/frontend/src/components/__tests__/b.test.tsx", "status": "failed",
     "assertionResults": [], "message": "Cannot find module './gone'"},
]
JEST_FAILING = ["utils/__tests__/a.test.ts::a subtracts", "components/__tests__/b.test.tsx"]


def test_jest_results_are_gated_the_same_way(tmp_path):
    j = _jest(tmp_path, JEST_SUITES)
    rc, out = _gate("check", "--jest", j, "--baseline", _baseline(tmp_path, JEST_FAILING), "--strict")
    assert rc == 0, out
    for missing in JEST_FAILING:      # a failed test, and a suite that failed to run
        rc, out = _gate("check", "--jest", j, "--baseline",
                        _baseline(tmp_path, [i for i in JEST_FAILING if i != missing]))
        assert rc == 1 and missing in out


def test_no_result_file_is_a_usage_error(tmp_path):
    rc, out = _gate("check", "--baseline", _baseline(tmp_path, []))
    assert rc == 2 and "--junit" in out


def test_update_writes_the_failures_and_keeps_the_header(junit, tmp_path):
    b = _baseline(tmp_path, ["stale::entry"], header="# why this file exists\n# second line\n\n")
    rc, _ = _gate("update", "--junit", junit, "--baseline", b)
    assert rc == 0
    lines = b.read_text().splitlines()
    assert lines[:2] == ["# why this file exists", "# second line"]
    assert sorted(l for l in lines if l and not l.startswith("#")) == sorted(ALL_FAILING)
    rc, _ = _gate("check", "--junit", junit, "--baseline", b, "--strict")
    assert rc == 0
