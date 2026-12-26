"""File content search as a service (app/utils/search_service.py; the
``file_search`` tool in app/mcp/tools/search_tools.py).

Reported 2026-12-24: every content search was a shell ``grep -r``, and on a
2.4 TB project 14 of them at 1 to 35 MB/s each throttled the machine.  The
service gives one interface over a fast engine, with a limit on how many
run at once, a time limit, shared results for identical searches, and
several patterns in one pass.

Every behaviour is asserted under both engines (ripgrep, and Python ``re``
where ripgrep is absent), since the caller cannot tell which one ran.  The
last section goes through the registered tool.
"""
import asyncio
import json
import os
import sys
import threading
import time

import pytest

os.environ.setdefault("ZIYA_TESTING", "1")
pytestmark = pytest.mark.skipif(sys.platform.startswith("win"), reason="POSIX only")

from app.utils import search_service as ss  # noqa: E402

ENGINES = ["python"] + (["rg"] if ss.find_rg() else [])

FILES = {
    "notes/a.md": "alpha needle one\nnothing here\nNEEDLE two needle\n",
    "notes/sub/b.txt": "beta\nneedle\n",
    "data/raw.csv": "id," + "x" * 5000 + ",needle," + "y" * 5000 + ",gamma\n",
    "x/notes/c.md": "needle\n",
    "x/d.md": "needle delta\n",
    ".hid/e.md": "needle\n",
    "top.md": "no match in this one\n",
    ".git/config": "needle\n",
}
ALL = {"notes/a.md", "notes/sub/b.txt", "data/raw.csv", "x/notes/c.md", "x/d.md", ".hid/e.md"}


@pytest.fixture
def tree(tmp_path, monkeypatch):
    root = tmp_path / "proj"
    for rel, text in FILES.items():
        p = root / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(text)
    (root / "bin.dat").write_bytes(b"\0\0\0needle\n")
    (root / ".ziya").mkdir()
    os.symlink("..", root / ".ziya" / "self")       # the loop of the report
    monkeypatch.delenv(ss.SLOTS_ENV, raising=False)
    monkeypatch.delenv(ss.ENGINE_ENV, raising=False)
    ss.reset_for_tests()
    yield root
    ss.reset_for_tests()


def _paths(result):
    return {r["path"] for r in result["results"]}


# ── what is searched ──────────────────────────────────────────────────────

@pytest.mark.parametrize("engine", ENGINES)
def test_files_mode_finds_every_text_file_once(tree, engine):
    r = ss.search(str(tree), pattern="needle", engine=engine)
    assert r["ok"] and r["complete"] and r["engine"] == engine
    # Not .git, not the binary file, and not a second time through the
    # symbolic link back to the project root.
    assert _paths(r) == ALL
    assert r["files_matched"] == len(ALL)
    assert r["searched"]["files"] >= len(ALL) + 1      # top.md was read too


GLOB_CASES = [
    (["*.md"], [], {"notes/a.md", "x/notes/c.md", "x/d.md", ".hid/e.md"}),
    (["notes/"], [], {"notes/a.md", "notes/sub/b.txt", "x/notes/c.md"}),     # any depth
    (["/notes/"], [], {"notes/a.md", "notes/sub/b.txt"}),                    # anchored
    (["x/*.md"], [], {"x/d.md"}),                                            # * stays in x/
    (["x/**"], [], {"x/d.md", "x/notes/c.md"}),
    ([], ["data/", ".hid/"], ALL - {"data/raw.csv", ".hid/e.md"}),
    ([], ["*.csv", "notes/sub"], ALL - {"data/raw.csv", "notes/sub/b.txt"}),
    (["*.md"], ["x/"], {"notes/a.md", ".hid/e.md"}),
]


@pytest.mark.parametrize("engine", ENGINES)
@pytest.mark.parametrize("include, exclude, want", GLOB_CASES)
def test_globs_mean_the_same_under_both_engines(tree, engine, include, exclude, want):
    r = ss.search(str(tree), pattern="needle", include=include, exclude=exclude, engine=engine)
    assert _paths(r) == want


@pytest.mark.parametrize("engine", ENGINES)
def test_a_symlink_to_the_project_root_is_searched_once_and_named(tree, engine):
    r = ss.search(str(tree), pattern="needle", path=".ziya/self", engine=engine)
    assert r["resolves_to"] == os.path.realpath(tree)
    assert _paths(r) == ALL


@pytest.mark.parametrize("engine", ENGINES)
def test_one_file_can_be_searched(tree, engine):
    r = ss.search(str(tree), pattern="needle", path="notes/a.md", mode="count", engine=engine)
    assert r["results"] == [{"path": "notes/a.md", "count": 2}]


# ── the three modes ───────────────────────────────────────────────────────

@pytest.mark.parametrize("engine", ENGINES)
def test_matches_mode_gives_line_numbers_and_cuts_long_lines(tree, engine):
    r = ss.search(str(tree), pattern="needle", mode="matches", ignore_case=True,
                  include=["notes/a.md", "data/"], engine=engine)
    rows = {(x["path"], x["line"]): x["text"] for x in r["results"]}
    assert rows[("notes/a.md", 1)] == "alpha needle one"
    assert rows[("notes/a.md", 3)] == "NEEDLE two needle"      # one row for two matches
    assert ("notes/a.md", 2) not in rows
    long = rows[("data/raw.csv", 1)]
    assert "needle" in long and len(long) < 2 * ss.LINE_BYTES   # of a 10 KB line
    assert long.startswith("…") and long.endswith("…")
    assert r["matches"] == 4 and r["lines_matched"] == 3


@pytest.mark.parametrize("engine", ENGINES)
def test_count_mode_counts_matches_per_file(tree, engine):
    r = ss.search(str(tree), pattern="needle", mode="count", ignore_case=True, engine=engine)
    counts = {x["path"]: x["count"] for x in r["results"]}
    assert counts["notes/a.md"] == 3 and counts["x/d.md"] == 1
    assert r["results"][0]["path"] == "notes/a.md"             # most matches first
    assert r["matches"] == sum(counts.values())


@pytest.mark.parametrize("engine", ENGINES)
def test_many_patterns_in_one_pass_say_which_matched_where(tree, engine):
    r = ss.search(str(tree), patterns=["needle", "gamma", "delta", "absent"], fixed=True,
                  by_pattern=True, engine=engine)
    assert r["by_pattern"]["needle"]["files"] == len(ALL)
    assert r["by_pattern"]["gamma"] == {"files": 1, "matches": 1}
    assert r["patterns_without_match"] == ["absent"]
    found = {x["path"]: x["patterns"] for x in r["results"]}
    assert found["data/raw.csv"] == ["gamma", "needle"]
    assert found["x/d.md"] == ["delta", "needle"]
    assert r["searched"]["files"] <= len(FILES) + 1            # one pass, not one per pattern


@pytest.mark.parametrize("engine", ENGINES)
def test_fixed_searches_for_the_text_as_written(tree, engine):
    (tree / "re.txt").write_text("call f(x) [here]\n")
    r = ss.search(str(tree), pattern="f(x) [", fixed=True, engine=engine)
    assert _paths(r) == {"re.txt"}
    with pytest.raises(ss.SearchError) as e:
        ss.search(str(tree), pattern="f(x) [", engine=engine)
    assert e.value.code == "bad_pattern" and "fixed=true" in str(e.value)


# ── bounds ────────────────────────────────────────────────────────────────

@pytest.mark.parametrize("engine", ENGINES)
def test_results_past_the_cap_go_to_a_file_analyze_can_read(tree, engine):
    r = ss.search(str(tree), pattern="needle", max_results=2, engine=engine)
    assert len(r["results"]) == 2 and r["truncated"] and r["files_matched"] == len(ALL)
    full = tree / r["full_results"]
    rows = [json.loads(line) for line in full.read_text().splitlines()]
    assert {x["path"] for x in rows} == ALL
    whole = ss.search(str(tree), pattern="needle", engine=engine)
    assert "full_results" not in whole and not whole.get("truncated")


@pytest.mark.parametrize("engine", ENGINES)
def test_files_over_max_file_mb_are_skipped_and_reported(tree, engine):
    r = ss.search(str(tree), pattern="needle", max_file_mb=0.005, engine=engine)
    assert _paths(r) == ALL - {"data/raw.csv"}
    assert r["skipped_large"]["files"] == 1
    assert r["skipped_large"]["largest"][0]["path"] == "data/raw.csv"


@pytest.mark.parametrize("engine", ENGINES)
def test_a_stopped_search_returns_what_it_has_marked_incomplete(tree, engine):
    r = ss.search(str(tree), pattern="needle", cancelled=lambda: True, engine=engine)
    assert r["complete"] is False and r["reason"] == "user_message"
    assert _paths(r) < ALL                                      # partial, not an error


def test_the_time_limit_ends_a_search(tree, monkeypatch):
    real = ss.walk_dirs

    def slow(*a, **kw):
        for i, item in enumerate(real(*a, **kw)):
            if i == 1:
                time.sleep(1.3)
            yield item

    monkeypatch.setattr(ss, "walk_dirs", slow)
    r = ss.search(str(tree), pattern="needle", timeout_s=1, engine="python")
    assert r["complete"] is False and r["reason"] == "timeout"
    assert "Narrow the search" in r["message"]


def test_bad_requests_are_refused_before_anything_runs(tree):
    for kw, code in (({}, "bad_request"),
                     ({"pattern": "a\nb"}, "bad_request"),
                     ({"pattern": "a", "mode": "lines"}, "bad_request"),
                     ({"patterns": ["a", "b"], "by_pattern": True}, "bad_request"),
                     ({"pattern": "a", "path": "no/such/dir"}, "not_found")):
        with pytest.raises(ss.SearchError) as e:
            ss.search(str(tree), **kw)
        assert e.value.code == code, kw


# ── unchanged directories are not read twice ─────────────────────────────

@pytest.mark.parametrize("engine", ENGINES)
@pytest.mark.parametrize("mode", ss.MODES)
def test_a_repeated_search_reads_nothing_and_answers_the_same(tree, engine, mode):
    first = ss.search(str(tree), pattern="needle", mode=mode, ignore_case=True, engine=engine)
    assert first["searched"]["files"] > 0 and "reused" not in first      # it did read
    again = ss.search(str(tree), pattern="needle", mode=mode, ignore_case=True, engine=engine)
    assert again["searched"] == {"files": 0, "bytes": 0}
    assert again["reused"]["files"] == first["searched"]["files"]
    for k in ("results", "files_matched", "matches", "lines_matched", "complete"):
        assert again.get(k) == first.get(k), k


@pytest.mark.parametrize("engine", ENGINES)
def test_only_changed_directories_are_read_again(tree, engine):
    kw = dict(patterns=["needle", "gamma"], fixed=True, by_pattern=True, engine=engine)
    first = ss.search(str(tree), **kw)
    assert "top.md" not in _paths(first)
    (tree / "top.md").write_text("now a needle\n")                 # changed, in the root
    (tree / "x" / "notes" / "c.md").unlink()                        # a match removed
    (tree / "fresh" / "deep").mkdir(parents=True)
    (tree / "fresh" / "deep" / "n.md").write_text("gamma\n")       # a new directory
    same_size = tree / "notes" / "sub" / "b.txt"                    # same length, new text
    st = same_size.stat()
    same_size.write_text("beta\nnoodle\n")
    assert same_size.stat().st_size == st.st_size
    os.utime(same_size, ns=(st.st_atime_ns, st.st_mtime_ns + 1_000_000_000))

    again = ss.search(str(tree), **kw)

    assert _paths(again) == (ALL | {"top.md", "fresh/deep/n.md"}) - {"x/notes/c.md",
                                                                     "notes/sub/b.txt"}
    assert again == dict(ss.search(str(tree), fresh=True, **kw), **{
        k: again[k] for k in ("searched", "reused", "elapsed_s") if k in again})
    # Read again: the root's files, notes/sub and the new directory.  Reused:
    # notes/, data/, x/ and .hid/.
    assert again["reused"]["files"] == 4
    assert 0 < again["searched"]["files"] < first["searched"]["files"]


@pytest.mark.parametrize("engine", ENGINES)
def test_fresh_and_incomplete_searches_do_not_reuse(tree, engine):
    stopped = ss.search(str(tree), pattern="needle", cancelled=lambda: True, engine=engine)
    assert stopped["complete"] is False
    full = ss.search(str(tree), pattern="needle", engine=engine)
    assert "reused" not in full and _paths(full) == ALL        # nothing kept from a partial one
    fresh = ss.search(str(tree), pattern="needle", fresh=True, engine=engine)
    assert "reused" not in fresh and fresh["searched"] == full["searched"]
    other = ss.search(str(tree), pattern="gamma", engine=engine)
    assert "reused" not in other                               # another search, another answer


# ── one machine, many callers ─────────────────────────────────────────────

@pytest.fixture
def held(tree, monkeypatch):
    """The Python engine, holding every search until ``release`` is set."""
    monkeypatch.setenv(ss.SLOTS_ENV, "1")
    ss.reset_for_tests()
    release, entered, calls = threading.Event(), threading.Event(), []
    real = ss._run_python

    def run(req, col, batches):
        calls.append(req["patterns"])
        entered.set()
        assert release.wait(20)
        real(req, col, batches)

    monkeypatch.setattr(ss, "_run_python", run)
    yield tree, release, entered, calls
    release.set()


def _bg(fn):
    box = {}

    def run():
        try:
            box["result"] = fn()
        except Exception as e:  # noqa: BLE001
            box["error"] = e

    t = threading.Thread(target=run, daemon=True)
    t.start()
    return t, box


def test_searches_past_the_limit_wait_and_are_refused_when_none_finishes(held):
    tree, release, entered, calls = held
    first, box = _bg(lambda: ss.search(str(tree), pattern="needle", engine="python"))
    assert entered.wait(10)
    assert ss.status()["running"] == 1
    with pytest.raises(ss.SearchError) as e:
        ss.search(str(tree), pattern="gamma", timeout_s=1, engine="python")
    assert e.value.code == "busy" and "shell grep" in str(e.value)
    assert calls == [["needle"]]                               # the second never ran
    release.set()
    first.join(20)
    assert box["result"]["complete"] and ss.status()["running"] == 0
    after = ss.search(str(tree), pattern="gamma", engine="python")
    assert _paths(after) == {"data/raw.csv"}                   # the slot came back


def test_an_identical_search_takes_the_running_ones_result(held):
    tree, release, entered, calls = held
    first, a = _bg(lambda: ss.search(str(tree), pattern="needle", engine="python"))
    assert entered.wait(10)
    second, b = _bg(lambda: ss.search(str(tree), pattern="needle", timeout_s=30, engine="python"))
    time.sleep(0.3)
    release.set()
    first.join(20)
    second.join(20)
    assert len(calls) == 1                                     # one scan for two callers
    assert b["result"]["shared"] is True
    assert _paths(b["result"]) == _paths(a["result"]) == ALL


# ── the seam: the registered tool ─────────────────────────────────────────

def _tool(**kw):
    from app.mcp.tools.search_tools import FileSearchTool
    loop = asyncio.get_event_loop_policy().new_event_loop()
    try:
        return loop.run_until_complete(FileSearchTool().execute(**kw))
    finally:
        loop.close()


@pytest.fixture
def proj(tree, monkeypatch):
    monkeypatch.setenv("ZIYA_USER_CODEBASE_DIR", str(tree))
    from app.context import set_project_root
    set_project_root(str(tree))
    return tree


def test_the_tool_is_offered_with_the_file_tools_and_overlaps_other_reads():
    from app.mcp.builtin_tools import get_builtin_tools_for_category
    from app.tool_batch import is_read_only_call
    names = [t.name for t in get_builtin_tools_for_category("fileio")]
    assert "file_search" in names and "file_read" in names
    assert is_read_only_call("file_search", {}) is True
    assert ss.tool_registered() is True


def test_the_tool_searches_the_project_and_returns_structured_rows(proj):
    r = _tool(patterns=["needle", "gamma"], fixed=True, by_pattern=True, exclude=[".hid/"])
    assert r["ok"] and r["complete"], r
    assert _paths(r) == ALL - {".hid/e.md"}
    assert r["by_pattern"]["gamma"]["files"] == 1
    m = _tool(pattern="two", path="notes", mode="matches")
    assert m["results"] == [{"path": "notes/a.md", "line": 3, "text": "NEEDLE two needle"}]


def test_the_tool_refuses_a_path_outside_the_project_and_a_bad_pattern(proj):
    out = _tool(pattern="root", path="/etc")
    assert out["ok"] is False and out["error"] == "path_refused"
    bad = _tool(pattern="(")
    assert bad["ok"] is False and bad["error"] == "bad_pattern"


def test_the_session_prompt_names_the_tool_only_when_it_is_offered(monkeypatch):
    from app.utils import session_context_prompt as scp
    on = scp.build_session_context_section(project_root=None, task_scope=None)
    assert "### Searching file contents" in on and "file_search" in on
    monkeypatch.setattr(ss, "tool_registered", lambda: False)
    off = scp.build_session_context_section(project_root=None, task_scope=None)
    assert "file_search" not in off


def test_an_agents_read_deny_rule_covers_the_search_path():
    from app.utils import agent_rules
    assert "file_search" in agent_rules.READ_TOOLS
