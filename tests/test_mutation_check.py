"""scripts/mutation_check.py and scripts/mutation_pytest_plugin.py.

The end-to-end tests build a three-file project in tmp_path, map it, and run
mutants against it through the script's own entry point, so they cover the
seams the tool depends on: the plugin being loaded into the pytest subprocess,
the map naming the test that executes a function and the test that only reads
it, test selection reading that map, and the copy being clean afterwards.
"""
import ast
import hashlib
import json
import os
import subprocess
import sys
import textwrap
from pathlib import Path

import pytest

SCRIPTS = Path(__file__).resolve().parent.parent / "scripts"
sys.path.insert(0, str(SCRIPTS))
import mutation_check as mc  # noqa: E402


# --------------------------------------------------------------------------- #
# Candidates
# --------------------------------------------------------------------------- #

SOURCE = textwrap.dedent('''\
    import logging
    logger = logging.getLogger(__name__)
    LIMIT = 3


    def pick(a, b):
        """Docstring with a number 7 in it."""
        if a < b and not a == 0:
            logger.info("picked %s", 5)
            return a
        helper(b)
        return b


    class Box:
        @staticmethod
        def full(n):
            return n >= LIMIT
    ''')


def _by_op(cands):
    out = {}
    for c in cands:
        out.setdefault(c["op"], []).append(c)
    return out


def test_every_operator_yields_a_mutant_that_parses_and_differs():
    cands = mc.candidates(SOURCE)
    ops = _by_op(cands)
    assert set(ops) == set(mc.OPERATORS)
    base = ast.dump(ast.parse(SOURCE))
    for c in cands:
        assert SOURCE[c["start"]:c["end"]] == c["old"]
        mutated = SOURCE[:c["start"]] + c["new"] + SOURCE[c["end"]:]
        assert ast.dump(ast.parse(mutated)) != base, c


def test_the_replacement_text_of_each_operator():
    ops = _by_op(mc.candidates(SOURCE))
    assert {(c["old"], c["new"]) for c in ops["CMP"]} == {("<", "<="), ("==", "!="), (">=", ">")}
    assert [(c["old"], c["new"]) for c in ops["BOOL"]] == [("and", "or")]
    assert [(c["old"], c["new"]) for c in ops["NOT"]] == [("not ", "")]
    assert ("3", "4") in {(c["old"], c["new"]) for c in ops["CONST"]}
    deleted = {c["old"] for c in ops["DEL"]}
    assert {"return a", "helper(b)", "return b", "LIMIT = 3"} <= deleted


def test_logging_and_docstrings_are_not_mutated():
    cands = mc.candidates(SOURCE)
    assert not [c for c in cands if "picked" in c["old"] or c["old"] == "5"]
    assert not [c for c in cands if c["old"] == "7" or "Docstring" in c["old"]]
    # Positive control: the statement beside the log call is mutated.
    assert [c for c in cands if c["old"] == "return a"]


def test_a_mutant_names_its_function_by_the_line_a_code_object_reports():
    cands = mc.candidates(SOURCE)
    ns = {}
    exec(compile(SOURCE.replace("helper(b)", "pass"), "m.py", "exec"), ns)
    in_pick = next(c for c in cands if c["old"] == "return a")
    assert in_pick["func"] == "pick"
    assert in_pick["func_line"] == ns["pick"].__code__.co_firstlineno
    # A decorated function starts at its decorator, as co_firstlineno does.
    in_full = next(c for c in cands if c["old"] == ">=")
    assert in_full["func"] == "Box.full"
    assert in_full["func_line"] == ns["Box"].full.__code__.co_firstlineno
    assert in_full["func_line"] == in_full["line"] - 2
    at_module = next(c for c in cands if c["old"] == "LIMIT = 3")
    assert at_module["func"] is None and at_module["func_line"] is None


def test_added_lines_reads_a_zero_context_diff():
    diff = textwrap.dedent("""\
        diff --git a/app/x.py b/app/x.py
        --- a/app/x.py
        +++ b/app/x.py
        @@ -10,0 +11,3 @@ def f():
        +a
        +b
        +c
        @@ -20 +23 @@
        -old
        +new
        @@ -30,2 +32,0 @@
        -gone
        -gone
        diff --git a/app/y.py b/app/y.py
        --- a/app/y.py
        +++ /dev/null
        @@ -1,2 +0,0 @@
        -x
        -y
        """)
    assert mc.added_lines(diff) == {"app/x.py": {11, 12, 13, 23}}


def test_sample_is_seeded_and_bounded():
    rows = [{"file": f, "start": i, "op": "DEL"} for f in ("a", "b") for i in range(20)]
    one = mc.sample(rows, 5, None, seed=3)
    assert one == mc.sample(rows, 5, None, seed=3) and len(one) == 5
    assert one != mc.sample(rows, 5, None, seed=4)
    per = mc.sample(rows, None, 2, seed=3)
    assert sorted(r["file"] for r in per) == ["a", "a", "b", "b"]


# --------------------------------------------------------------------------- #
# End to end on a small project
# --------------------------------------------------------------------------- #

CALC = textwrap.dedent('''\
    def add(a, b):
        return a + b


    def is_big(n):
        return n > 10


    def unused(n):
        if n == 1:
            return 0
        return n
    ''')

TEST_BEHAVIOUR = textwrap.dedent('''\
    from app import calc


    def test_is_big():
        assert calc.is_big(11) and not calc.is_big(10)


    def test_import_only():
        import app.lazy         # runs the module body, calls nothing


    def test_add_runs():
        calc.add(1, 2)          # executes add and asserts nothing
    ''')

TEST_TEXT = textwrap.dedent('''\
    import inspect
    from pathlib import Path

    from app import calc

    SRC = (Path(__file__).parent.parent / "app" / "calc.py").read_text()


    def test_unused_guards_one():
        assert "if n == 1:" in SRC


    def test_add_is_an_addition():
        assert "a + b" in inspect.getsource(calc.add)


    def test_is_big_compares():
        # linecache holds calc.py by now, so nothing is opened for this.
        assert "n > 10" in inspect.getsource(calc.is_big)
    ''')


@pytest.fixture(scope="module")
def project(tmp_path_factory):
    root = tmp_path_factory.mktemp("mutproj")
    tree = root / "tree"
    (tree / "app").mkdir(parents=True)
    (tree / "tests").mkdir()
    (tree / "app" / "__init__.py").write_text("")
    (tree / "app" / "calc.py").write_text(CALC)
    (tree / "app" / "lazy.py").write_text("VALUE = len('abc')\n\n\ndef f():\n    return VALUE\n")
    (tree / "tests" / "test_behaviour.py").write_text(TEST_BEHAVIOUR)
    (tree / "tests" / "test_text.py").write_text(TEST_TEXT)
    (tree / "pytest.ini").write_text("[pytest]\nmarkers =\n    integration: x\n")
    assert mc.main(["map", "--copy", str(tree), "--out", str(root / "map"), "--shards", "2"]) == 0
    return root


def _digest(path):
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def test_the_map_separates_executing_from_reading(project):
    tm = mc.TestMap(str(project / "map"))
    assert not tm.bad
    assert len(tm.tests) == 6
    add_line = CALC.splitlines().index("def add(a, b):") + 1
    big_line = CALC.splitlines().index("def is_big(n):") + 1
    unused_line = CALC.splitlines().index("def unused(n):") + 1
    entered = tm.entered["app/calc.py"]
    assert entered[add_line] == {"tests/test_behaviour.py"}
    assert entered[big_line] == {"tests/test_behaviour.py"}
    assert unused_line not in entered
    # Reading is seen both ways: the module-level read_text and the
    # inspect.getsource inside a test.  Importing calc is neither.
    assert tm.readers["app/calc.py"] == {"tests/test_text.py"}
    assert tm.text_only_tests("app/calc.py") == {
        "tests/test_text.py::test_unused_guards_one",
        "tests/test_text.py::test_add_is_an_addition",
        "tests/test_text.py::test_is_big_compares"}
    assert "tests/test_behaviour.py" not in tm.readers.get("app/calc.py", set())
    # Importing a module inside a test is not executing it.
    assert "app/lazy.py" not in tm.executed
    assert "app/calc.py" in tm.executed


def _records(project):
    return [json.loads(line) for shard in (project / "map").glob("shard_*.jsonl")
            for line in shard.read_text().splitlines()]


def test_a_read_made_while_a_test_file_is_imported_is_recorded(project):
    # SRC = ....read_text() at module level: seen by the audit hook only.
    assert {"k": "r", "tf": "tests/test_text.py", "f": "app/calc.py", "kind": "open"} in \
        _records(project)


def test_inspect_getsource_is_recorded_when_linecache_already_holds_the_file(project):
    # The second inspect.getsource of calc.py opens nothing (linecache serves
    # it), so only the findsource wrapper can see it.
    reads = {r["t"].split("::")[1]: r.get("r", []) for r in _records(project) if r["k"] == "t"}
    want = [["app/calc.py", "inspect", "tests/test_text.py"]]
    assert reads["test_add_is_an_addition"] == want
    assert reads["test_is_big_compares"] == want
    assert reads["test_is_big"] == []


def _mutants(project, **where):
    cands = [dict(c, file="app/calc.py") for c in mc.candidates(CALC)]
    out = [c for c in cands if all(c[k] == v for k, v in where.items())]
    for c in out:
        c["id"] = f"{c['file']}:{c['line']}:{c['op']}:{c['start']}"
    return out


def _run(project, mutants, name, arms="all"):
    path = project / f"{name}.jsonl"
    path.write_text("".join(json.dumps(m) + "\n" for m in mutants))
    out = project / name
    rc = mc.main(["run", "--copy", str(project / "tree"), "--map", str(project / "map"),
                  "--mutants", str(path), "--out", str(out), "--arms", arms, "--jobs", "2"])
    assert rc == 0
    return {(r["id"], r["arm"]): r for r in mc.load_results(str(out))}


def test_run_kills_survives_and_leaves_the_copy_clean(project):
    before = _digest(project / "tree" / "app" / "calc.py")
    big = _mutants(project, old=">")              # n > 10 -> n >= 10: asserted
    add = _mutants(project, old="return a + b")   # executed, nothing asserted, text test pins it
    unused = _mutants(project, old="return n")    # nothing executes or pins it
    eq = _mutants(project, old="==")              # only the text test pins it
    assert len(big) == len(add) == len(unused) == len(eq) == 1
    res = _run(project, big + add + unused + eq, "run_all")
    v = {m["old"]: res[(m["id"], "all")] for m in big + add + unused + eq}
    assert v[">"]["verdict"] == "killed"
    # Both a behaviour test and a text test catch it; the narrower file runs first.
    assert v[">"]["killer"] in {"tests/test_behaviour.py::test_is_big",
                                "tests/test_text.py::test_is_big_compares"}
    # Selected by the map, not by coverage alone: the text tests are run too.
    assert v["return a + b"]["verdict"] == "killed"
    assert v["return a + b"]["killer"] == "tests/test_text.py::test_add_is_an_addition"
    assert v["=="]["verdict"] == "killed"
    assert v["=="]["killer"] == "tests/test_text.py::test_unused_guards_one"
    assert v["return n"]["verdict"] == "survived"
    assert _digest(project / "tree" / "app" / "calc.py") == before
    assert mc.summarize(list(res.values())) == {"all": {"killed": 3, "survived": 1}}


def test_arms_attribute_a_kill_to_executing_or_to_reading_tests(project):
    add = _mutants(project, old="return a + b")
    big = _mutants(project, old=">")
    res = _run(project, add + big, "run_arms", arms="exec,text")
    # add() is executed by a test that asserts nothing: only reading notices.
    assert res[(add[0]["id"], "exec")]["verdict"] == "survived"
    assert res[(add[0]["id"], "text")]["verdict"] == "killed"
    # is_big() is killed by both: a behaviour test and a text test.
    assert res[(big[0]["id"], "exec")]["killer"] == "tests/test_behaviour.py::test_is_big"
    assert res[(big[0]["id"], "text")]["killer"] == "tests/test_text.py::test_is_big_compares"


def test_a_test_failing_on_the_clean_tree_is_not_a_kill(tmp_path):
    tree = tmp_path / "tree"
    (tree / "app").mkdir(parents=True)
    (tree / "tests").mkdir()
    (tree / "app" / "__init__.py").write_text("")
    (tree / "app" / "calc.py").write_text(CALC)
    (tree / "tests" / "test_red.py").write_text(
        "from app import calc\n\n\ndef test_red():\n    calc.is_big(1)\n    assert False\n")
    # Passes while the map is made and fails ever after: not the mutant's doing.
    (tree / "tests" / "test_once.py").write_text(
        "from pathlib import Path\nfrom app import calc\n\n\ndef test_once():\n"
        "    calc.is_big(1)\n    marker = Path(__file__).with_suffix('.ran')\n"
        "    assert not marker.exists()\n    marker.write_text('x')\n")
    assert mc.main(["map", "--copy", str(tree), "--out", str(tmp_path / "map"),
                    "--shards", "1"]) == 0
    tm = mc.TestMap(str(tmp_path / "map"))
    assert tm.bad == {"tests/test_red.py::test_red"}
    assert (tree / "tests" / "test_once.ran").exists()
    m = [c for c in mc.candidates(CALC) if c["old"] == ">"][0]
    m.update(file="app/calc.py", id="m1")
    (tmp_path / "m.jsonl").write_text(json.dumps(m) + "\n")
    assert mc.main(["run", "--copy", str(tree), "--map", str(tmp_path / "map"), "--mutants",
                    str(tmp_path / "m.jsonl"), "--out", str(tmp_path / "out"), "--jobs", "1"]) == 0
    (r,) = mc.load_results(str(tmp_path / "out"))
    # test_red is left out as failing on the clean tree; test_once fails on
    # the mutant and on the clean file alike, so it is not a kill either.
    assert r["verdict"] == "no_tests"
    assert "killer" not in r


def test_run_refuses_a_map_made_from_another_tree(project, tmp_path, capsys):
    other = tmp_path / "tree"
    mc.clone(str(project / "tree"), str(other))
    (other / "app" / "calc.py").write_text(CALC + "\n# changed\n")
    (tmp_path / "m.jsonl").write_text("")
    rc = mc.main(["run", "--copy", str(other), "--map", str(project / "map"), "--mutants",
                  str(tmp_path / "m.jsonl"), "--out", str(tmp_path / "out")])
    assert rc == 2
    assert "different tree" in capsys.readouterr().err


def test_gen_restricts_to_the_lines_a_diff_added(project, tmp_path):
    repo = tmp_path / "repo"
    (repo / "app").mkdir(parents=True)
    git = lambda *a: subprocess.run(["git", "-c", "user.email=t@t", "-c", "user.name=t", *a],  # noqa: E731
                                    cwd=repo, check=True, capture_output=True)
    git("init", "-q")
    (repo / "app" / "calc.py").write_text(CALC.replace("return n > 10", "return n > 9"))
    git("add", ".")
    git("commit", "-qm", "base")
    (repo / "app" / "calc.py").write_text(CALC)
    out = tmp_path / "gen.jsonl"
    assert mc.main(["gen", "--copy", str(repo), "--repo", str(repo), "--diff", "HEAD",
                    "--out", str(out)]) == 0
    rows = [json.loads(line) for line in out.read_text().splitlines()]
    big_line = CALC.splitlines().index("    return n > 10") + 1
    assert rows and {r["line"] for r in rows} == {big_line}
    assert {r["op"] for r in rows} == {"CMP", "CONST", "DEL"}


def test_copy_leaves_out_state_and_caches(tmp_path):
    src = tmp_path / "src"
    for d in ("app/__pycache__", ".ziya", "node_modules/x", "frontend/node_modules/y",
              "frontend/src", ".git"):
        (src / d).mkdir(parents=True)
    (src / "app" / "a.py").write_text("x = 1\n")
    (src / "app" / "__pycache__" / "a.pyc").write_text("")
    (src / "frontend" / "src" / "a.ts").write_text("")
    (src / ".git" / "HEAD").write_text("")
    mc.make_copy(str(src), str(tmp_path / "dest"))
    have = {str(p.relative_to(tmp_path / "dest")) for p in (tmp_path / "dest").rglob("*")
            if p.is_file()}
    assert have == {"app/a.py", "frontend/src/a.ts", ".git/HEAD"}
