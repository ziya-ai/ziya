"""A recursive grep over a huge tree is sized before ``job_start`` runs it
(app/utils/scan_guard.py, hooked in app/mcp/tools/job_tools.py).

Reported 2026-12-24: 1,570 recursive-grep jobs in one project, 33 killed at
the 6 h default cap with nothing usable, three of them scans of the whole
2.4 TB project reached through a symlink under ``.ziya/``.

The limit is set to a few kilobytes here so small temp trees stand in for
the large ones.  The last section runs the real tool: a refusal there means
no job directory and no process.
"""
import asyncio
import os
import sys

import pytest

os.environ.setdefault("ZIYA_TESTING", "1")
pytestmark = pytest.mark.skipif(sys.platform.startswith("win"), reason="POSIX only")

from app.utils import scan_guard as sg  # noqa: E402

KB4 = str(4096 / (1 << 30))             # a 4 KiB limit, in GB


@pytest.fixture
def tree(tmp_path, monkeypatch):
    """proj/{notes/a.md (small), data/raw.csv (big), .ziya/self -> proj}."""
    root = tmp_path / "proj"
    (root / "notes").mkdir(parents=True)
    (root / "data").mkdir()
    (root / ".ziya").mkdir()
    (root / "notes" / "a.md").write_text("needle\n")
    (root / "data" / "raw.csv").write_text("needle," + "x" * 20_000 + "\n")
    os.symlink("..", root / ".ziya" / "self")
    monkeypatch.setenv(sg.LIMIT_ENV, KB4)
    return root


# ── finding the scans ─────────────────────────────────────────────────────

@pytest.mark.parametrize("cmd, targets", [
    ("grep -rIlE 'a|b' /x/y 2>/dev/null | wc -l", ["/x/y"]),
    ("grep -rn foo dir1 dir2 > out.txt; echo done", ["dir1", "dir2"]),
    ("LC_ALL=C grep -R -F -f keys.txt data/", ["data/"]),
    ("grep --recursive -e foo -e bar .", ["."]),
    ("grep -r foo", ["."]),
    ("for k in a b; do grep -rF $k data/; done", ["data/"]),
    ("rgrep foo src", ["src"]),
    ("grep -rl foo a 2>&1 | head", ["a"]),
])
def test_recursive_greps_are_found_with_their_targets(cmd, targets):
    scans = sg.find_scans(cmd, "/cwd")
    assert [s["targets"] for s in scans] == [targets]


@pytest.mark.parametrize("cmd", [
    "grep foo file.txt",                    # not recursive
    "grep -c -e r file.txt",                # 'r' is the pattern, not a flag
    "rg -l foo .",                          # not judged
    "echo 'grep -r x /'",                   # an argument, not a command
    "find . -name '*.md' | xargs grep -l foo",
])
def test_other_commands_are_not_scans(cmd):
    assert sg.find_scans(cmd, "/cwd") == []


def test_cd_moves_the_directory_a_later_grep_runs_in():
    scans = sg.find_scans("cd .ziya/self && grep -r foo .", "/p")
    assert scans[0]["cwd"] == "/p/.ziya/self"


def test_a_quoted_alternation_is_one_pattern_not_a_pipeline():
    (scan,) = sg.find_scans("grep -rE 'a|b|c' docs", "/p")
    assert scan["patterns"] == ["a|b|c"] and scan["targets"] == ["docs"]


# ── sizing ────────────────────────────────────────────────────────────────

def test_a_tree_over_the_limit_is_refused_and_names_what_it_resolves_to(tree):
    a = sg.assess("grep -rl needle data", None, str(tree))
    assert a["over_limit"] and a["bytes"] >= 4096
    text = sg.refusal(a, None)
    assert text and os.path.realpath(tree / "data") in text
    assert "max_runtime_s" in text and "--include" in text


def test_a_small_target_is_admitted(tree):
    a = sg.assess("grep -rl needle notes", None, str(tree))
    assert a is not None and not a["over_limit"] and a["complete"]
    assert a["files"] == 1                  # the walk ran: positive control
    assert sg.refusal(a, None) is None


def test_include_and_exclude_dir_narrow_what_is_counted(tree):
    wide = sg.assess("grep -rl needle .", None, str(tree))
    assert wide["over_limit"]
    by_type = sg.assess("grep -rl --include='*.md' needle .", None, str(tree))
    by_dir = sg.assess("grep -rl --exclude-dir=data needle .", None, str(tree))
    for a in (by_type, by_dir):
        assert not a["over_limit"] and a["files"] >= 1
        assert sg.refusal(a, None) is None


def test_a_symlink_to_the_project_root_is_named_as_the_whole_project(tree):
    """``.ziya/<name> -> ..``: the target reads like a subdirectory."""
    for cmd, cwd in (("grep -r needle .ziya/self/", None),
                     ("cd .ziya/self && grep -r needle .", None),
                     ("grep -r needle .", ".ziya/self")):
        a = sg.assess(cmd, cwd, str(tree))
        t = a["targets"][0]
        assert t["resolves_to"] == os.path.realpath(tree), cmd
        assert t.get("whole_project") and a["over_limit"], cmd
        assert "whole project root" in sg.refusal(a, None)


def test_an_explicit_runtime_admits_the_scan_with_a_hint(tree):
    a = sg.assess("grep -rl needle .", None, str(tree))
    assert sg.refusal(a, 600) is None
    assert any("max_runtime_s" in h for h in sg.hints(a))


def test_the_walk_stops_at_its_time_budget(tree, monkeypatch):
    monkeypatch.setenv(sg.LIMIT_ENV, "1000")
    a = sg.assess("grep -r needle .", None, str(tree), budget_s=-1.0)
    assert a is not None and a["complete"] is False and not a["over_limit"]
    assert sg.refusal(a, None) is None      # unknown is admitted


def test_zero_turns_the_check_off(tree, monkeypatch):
    monkeypatch.setenv(sg.LIMIT_ENV, "0")
    assert sg.assess("grep -r needle .", None, str(tree)) is None


def test_slow_pattern_shapes_are_named(tree):
    a = sg.assess("grep -roiE '.{0,200}(needle).{0,200}' notes", None, str(tree))
    assert any(".{0,N}" in n for n in a["notes"])
    b = sg.assess("grep -rF -f keys.txt notes", None, str(tree))
    assert any("-f" in n for n in b["notes"])


def test_an_unparsable_command_is_not_judged(tree):
    assert sg.assess("grep -r 'unterminated .", None, str(tree)) is None


# ── the seam: job_start ───────────────────────────────────────────────────

@pytest.fixture
def proj(tree, tmp_path, monkeypatch):
    monkeypatch.setenv("ZIYA_USER_CODEBASE_DIR", str(tree))
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    (tmp_path / "home").mkdir()
    from app.context import set_project_root
    set_project_root(str(tree))
    import app.jobs.manager as mgr_mod
    import app.jobs.policy as pol_mod
    mgr_mod._MANAGER = None
    pol_mod._POLICY = pol_mod._ShellPolicy()
    yield tree
    try:
        for st in mgr_mod.get_job_manager().list(str(tree)):
            if st["state"] == "running":
                mgr_mod.get_job_manager().kill(st["job_id"])
    except Exception:  # noqa: BLE001
        pass


def _start(**kw):
    from app.mcp.tools.job_tools import JobStartTool
    loop = asyncio.get_event_loop_policy().new_event_loop()
    try:
        return loop.run_until_complete(JobStartTool().execute(**kw))
    finally:
        loop.close()


def _job_dirs(root):
    d = root / ".ziya" / "jobs"
    return sorted(p.name for p in d.iterdir()) if d.is_dir() else []


def test_job_start_refuses_the_oversized_scan_and_starts_nothing(proj):
    r = _start(command="grep -rl needle .ziya/self/ | wc -l")
    assert r["ok"] is False and r["error"] == "scan_too_large", r
    assert "whole project root" in r["message"]
    assert _job_dirs(proj) == []


def test_job_start_runs_the_narrowed_scan(proj):
    r = _start(command="grep -rl --include='*.md' needle .", wait_s=20)
    assert r.get("ok") is True and r["state"] == "exited", r
    assert "notes/a.md" in r["tail"]


def test_job_start_runs_the_oversized_scan_when_a_runtime_is_given(proj):
    r = _start(command="grep -rl needle data", max_runtime_s=30, wait_s=20)
    assert r.get("ok") is True and r["state"] == "exited", r
    assert "data/raw.csv" in r["tail"]
    assert any("max_runtime_s" in h for h in r["scan_hints"])
