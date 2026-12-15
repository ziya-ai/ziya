"""Integration review of data-reuse slice 1 (design/data-reuse-spec.md §0.4.6).

Seams across lanes H4 (interval_join / asof_join), H5 (entity sets),
H6 (clean job env, cache dir, cache_status) and H7 (advisory lint).
Each test drives the real tool classes; failures here are recorded in
.ziya/data-reuse/integration-findings.json.
"""
import asyncio
import os
import re
import subprocess
from pathlib import Path
from unittest.mock import patch

import pytest

os.environ.setdefault("ZIYA_TESTING", "1")

REPO = Path(__file__).resolve().parent.parent


def _run(coro):
    return asyncio.get_event_loop_policy().new_event_loop().run_until_complete(coro)


@pytest.fixture
def proj(tmp_path, monkeypatch):
    monkeypatch.setenv("ZIYA_HOME", str(tmp_path / "home"))
    monkeypatch.setenv("HOME", str(tmp_path / "userhome"))
    (tmp_path / "userhome").mkdir()
    root = tmp_path / "proj"
    root.mkdir()
    monkeypatch.setenv("ZIYA_USER_CODEBASE_DIR", str(root))
    from app.context import set_project_root
    set_project_root(str(root))
    import app.jobs.manager as mgr_mod
    import app.jobs.policy as pol_mod
    mgr_mod._MANAGER = None
    pol_mod._POLICY = pol_mod._ShellPolicy()
    yield root
    try:
        for st in mgr_mod.get_job_manager().list(str(root)):
            if st["state"] == "running":
                mgr_mod.get_job_manager().kill(st["job_id"])
    except Exception:  # noqa: BLE001
        pass


# -- registration / description seams ------------------------------------------------

@pytest.mark.parametrize("getter,cls_path,tool_name,category", [
    ("get_dataset_tools", "app.mcp.tools.dataset_tools.EntitySetSaveTool", "entity_set_save", "datasets"),
    ("get_dataset_tools", "app.mcp.tools.dataset_tools.EntitySetGetTool", "entity_set_get", "datasets"),
    ("get_job_tools", "app.mcp.tools.job_tools.CacheStatusTool", "cache_status", "jobs"),
])
def test_new_tool_registered_instantiates_and_is_named(getter, cls_path, tool_name, category):
    import importlib
    from app.mcp import builtin_tools as bt
    mod, cls_name = cls_path.rsplit(".", 1)
    cls = getattr(importlib.import_module(mod), cls_name)
    assert cls in getattr(bt, getter)()
    assert cls in bt.get_builtin_tools_for_category(category)
    inst = cls()
    assert inst.name == tool_name and callable(inst.execute)
    assert isinstance(inst.description, str) and len(inst.description) > 40
    assert inst.InputSchema.model_json_schema()["properties"]
    assert tool_name in bt.BUILTIN_TOOL_CATEGORIES[category]["description"]


def test_data_section_names_macros_and_citation_rule_and_no_slice2_tool(monkeypatch):
    monkeypatch.setattr("app.mcp.builtin_tools.is_builtin_category_enabled", lambda n: True)
    from app.utils.session_context_prompt import _format_data_section, _format_jobs_section
    text = "\n".join(_format_data_section())
    assert "interval_join" in text and "asof_join" in text
    assert "entity_set_save" in text and "@name@vN" in text
    jobs = "\n".join(_format_jobs_section())
    assert "cache_status" in jobs
    # dataset_append and dataset_search exist now (design/dataset-reuse.md);
    # the names below were proposed and not built.
    for absent in ("dataset_pull", "dataset_find", "dataset_missing",
                   "ZIYA_DATA_SINK", "ziya cache", "start_internal"):
        assert absent not in text and absent not in jobs, absent


def test_analyze_description_renders_both_macros():
    from app.mcp.tools.dataset_tools import AnalyzeTool
    from app.utils.analytics.primitives import DESCRIPTIONS
    desc = AnalyzeTool().description
    assert DESCRIPTIONS["interval_join"] in desc and DESCRIPTIONS["asof_join"] in desc
    assert "'@name@vN'" in desc


# -- analyze through the tool --------------------------------------------------------

def _analyze(root, **kw):
    from app.mcp.tools.dataset_tools import AnalyzeTool
    return _run(AnalyzeTool().execute(_workspace_path=str(root), **kw))


def test_chained_join_through_tool_on_registered_datasets_keeps_both_flags(proj):
    pytest.importorskip("duckdb")
    from app.utils import dataset_store as ds
    from app.utils.analytics.primitives import CHAINING_EXAMPLE
    reg = lambda recs: ds.register_dataset(records=recs, project_root=str(proj))["id"]  # noqa: E731
    bins = reg([{"tiid": "a", "w": 5}, {"tiid": "a", "w": 12}, {"tiid": "b", "w": 3}])
    legs = reg([{"tiid": "a", "s": 0, "e": 10, "leg_rank": 1}, {"tiid": "a", "s": 0, "e": 10, "leg_rank": 1},
                {"tiid": "a", "s": 10, "e": 20, "leg_rank": 1}])
    sw = reg([{"tiid": "a", "since": 0, "ver": "v1"}, {"tiid": "a", "since": 10, "ver": "v2"},
              {"tiid": "a", "since": 10, "ver": "v2b"}])
    # Plain interval_join: the specified columns.
    out = _analyze(proj, sql="SELECT * FROM interval_join(b, l, 'tiid', 'w', 's', 'e') ORDER BY tiid, w",
                   inputs={"b": bins, "l": legs})
    assert out.get("id", "").startswith("ds_"), out
    assert [c["name"] for c in out["columns"]][-3:] == ["iv", "n_matches", "ambiguous"]
    out = _analyze(proj, sql=CHAINING_EXAMPLE + " ORDER BY tiid, w",
                   inputs={"bins": bins, "contact_legs": legs, "sw_versions": sw})
    assert out.get("id", "").startswith("ds_"), out
    cols = [c["name"] for c in out["columns"]]
    assert {"leg_ambiguous", "sw_ambiguous", "leg", "sw"} <= set(cols)
    assert "ambiguous" not in cols
    by = {(r["tiid"], r["w"]): r for r in out["rows"]}
    assert by[("a", 5)]["leg_ambiguous"] is True and by[("a", 5)]["sw_ambiguous"] is False
    assert by[("a", 12)]["leg_ambiguous"] is False and by[("a", 12)]["sw_ambiguous"] is True


def test_entity_set_and_dataset_id_in_one_query(proj):
    pytest.importorskip("duckdb")
    from app.utils import dataset_store as ds
    from app.mcp.tools.dataset_tools import EntitySetSaveTool
    dsid = ds.register_dataset(records=[{"host": "h1", "n": 1}, {"host": "h2", "n": 2},
                                        {"host": "h3", "n": 4}], project_root=str(proj))["id"]
    saved = _run(EntitySetSaveTool().execute(_workspace_path=str(proj), name="hosts", ids=["h1", "h3"]))
    assert saved["ref"] == "@hosts@v1", saved
    # ds_ id named in the SQL (no input entry) plus '@name' in inputs.
    out = _analyze(proj, sql=f"SELECT d.host, d.n FROM {dsid} d JOIN s ON d.host = s.id ORDER BY 1",
                   inputs={"s": "@hosts"})
    assert out.get("rows") == [{"host": "h1", "n": 1}, {"host": "h3", "n": 4}], out
    # ds_ id as an input alias next to '@name@vN'.
    out = _analyze(proj, sql="SELECT count(*) AS k FROM d JOIN s ON d.host = s.id",
                   inputs={"d": dsid, "s": "@hosts@v1"})
    assert out.get("rows") == [{"k": 2}], out
    lin = ds.load_meta(out["id"])["lineage"]["inputs"]
    assert {i.get("alias") for i in lin} == {"d", "s"}
    assert next(i for i in lin if i["alias"] == "s")["ref"] == "@hosts@v1"
    assert next(i for i in lin if i["alias"] == "d")["id"] == dsid


def test_legacy_dataset_works_through_every_dataset_tool(proj):
    """A dataset registered by HEAD code (no entity sets anywhere) still works."""
    pytest.importorskip("duckdb")
    from app.utils import dataset_store as ds
    from app.mcp.tools import dataset_tools as dt
    dsid = ds.register_dataset(records=[{"a": 1}, {"a": 2}], project_root=str(proj),
                               conversation_id=None)["id"]
    assert "entity_set" not in str(ds.load_meta(dsid))
    w = str(proj)
    d = _run(dt.DatasetDescribeTool().execute(_workspace_path=w, id=dsid))
    assert d.get("id") == dsid and d.get("row_count") == 2, d
    p = _run(dt.DatasetPreviewTool().execute(_workspace_path=w, id=dsid))
    assert [r["a"] for r in p["rows"]] == [1, 2], p
    a = _analyze(proj, sql=f"SELECT sum(a) AS s FROM {dsid}")
    assert a.get("rows") == [{"s": 3}], a
    if "name_contains" in dt.DatasetListInput.model_fields:      # slice A of design/dataset-reuse.md
        lst = _run(dt.DatasetListTool().execute(_workspace_path=w))
        assert dsid in [x["id"] for x in lst["datasets"]] and "entity_sets" not in lst
        assert _run(dt.EntitySetListTool().execute(_workspace_path=w))["entity_sets"] == []
    else:
        lst = _run(dt.DatasetListTool().execute(_workspace_path=w, all_conversations=True))
        assert dsid in [x["id"] for x in lst["datasets"]] and lst["entity_sets"] == []


# -- H6: env, cache dir, withdrawn items -------------------------------------------------

def test_job_and_shell_child_get_same_cache_dir_for_same_conversation(proj):
    import json
    from app.mcp.tools import job_tools
    from app.mcp_servers import shell_server as ss
    from app.utils.evidence import scope
    cmd = ("python3 -c 'import json,os;print(\"PROBE=\"+json.dumps([os.environ.get(\"ZIYA_CACHE_DIR\"),"
           "os.environ.get(\"ZIYA_CACHE_OWNER\"),os.environ.get(\"ZIYA_DATA_SINK\")]))'")
    r = _run(job_tools.JobStartTool().execute(command=cmd, wait_s=20, conversation_id="conv-int-1"))
    assert r["ok"] is True and r["exit_code"] == 0, r
    page = _run(job_tools.JobReadTool().execute(job_id=r["job_id"], max_records=500))
    text = "".join(x.get("text", "") for x in page["records"] if x.get("t") == "output")
    (line,) = [l for l in text.splitlines() if l.startswith("PROBE=")]
    job_dir, job_owner, job_sink = json.loads(line[len("PROBE="):])
    env = scope.build_envelope(str(proj), "conv-int-1")
    tok = ss._LEDGER_SCOPE.set(env)
    try:
        child = ss._clean_child_env()
    finally:
        ss._LEDGER_SCOPE.reset(tok)
    assert job_dir and job_dir == child["ZIYA_CACHE_DIR"]
    assert job_owner == child["ZIYA_CACHE_OWNER"] == "conv:conv-int-1"
    assert job_sink is None and "ZIYA_DATA_SINK" not in child


def test_shell_child_cache_dir_survives_ledger_envelope_failure(proj, monkeypatch):
    """A job falls back to cache_envelope when build_envelope fails; the shell
    child must get the owner's cache dir in the same situation (§6.2)."""
    import app.utils.evidence.scope as scope
    from app.jobs.policy import child_env
    monkeypatch.setattr(scope, "issue", lambda *a, **k: (_ for _ in ()).throw(RuntimeError("no key")))
    job_env = child_env(dict(os.environ), project_root=str(proj), cwd=str(proj), job_id="job_x",
                        conversation_id="conv-int-2")
    assert job_env.get("ZIYA_CACHE_OWNER") == "conv:conv-int-2"
    # What the MCP manager hands the shell server for the same call.
    envelope = scope.build_envelope(str(proj), "conv-int-2")
    assert envelope and envelope.get("cache_dir") == job_env["ZIYA_CACHE_DIR"], envelope


def test_nothing_sets_data_sink_and_nothing_withdrawn_implemented():
    out = subprocess.run(
        ["git", "grep", "-n", "-E",
         r"reserve\(|ZIYA_JOB_PKG_ROOT|ZIYA_DATA_SINK_REQUIRED|plan_delegated_runs|ZIYA_JOB_USER_PYTHONPATH"
         r"|ZIYA_JOB_ZIYA_PREFIX|ZIYA_JOB_INHERIT_ENV|ZIYA_JOB_INTERNAL|ZIYA_DATA_SINK|start_internal",
         "--", "app/"], cwd=REPO, capture_output=True, text=True)
    assert out.returncode == 1, out.stdout  # 1 = no match
    # Untracked new modules are not seen by git grep: scan them too.
    for f in ("app/utils/entity_sets.py", "app/utils/cache_hygiene.py", "app/utils/script_lint.py"):
        src = (REPO / f).read_text()
        assert not re.search(r"reserve\(|ZIYA_DATA_SINK|plan_delegated_runs|ZIYA_JOB_PKG_ROOT", src), f
    assert "ZIYA_JOB_ID" in (REPO / "app/jobs/policy.py").read_text()  # positive control


def test_wrap_py_unchanged():
    r = subprocess.run(["git", "diff", "--quiet", "HEAD", "--", "app/jobs/wrap.py"], cwd=REPO)
    assert r.returncode == 0
    assert (REPO / "app/jobs/wrap.py").is_file()


def test_h6_job_tools_changes_survived_h7_edit():
    from app.mcp.tools import job_tools as jt
    assert "inherit_env" in jt.JobStartInput.model_fields
    assert callable(jt._add_import_hint) and callable(jt._script_lint_hints)
    assert "clean" in jt.JobStartTool().description and "lint_hints" in jt.JobStartTool().description
    import inspect
    src = inspect.getsource(jt.JobStartTool.execute)
    assert "inherit_env=bool(kwargs.get(\"inherit_env\"))" in src and "_script_lint_hints(" in src
    for cls in (jt.JobWaitTool, jt.JobStatusTool, jt.JobReadTool):
        assert "_add_import_hint" in inspect.getsource(cls.execute), cls


# -- H7: lint through FileWriteTool -------------------------------------------------------

SCRUB = 'import sys\nsys.path[:] = [p for p in sys.path if "x" not in p]\n'


def _write(root, **kw):
    from app.mcp.tools.fileio import FileWriteTool
    with patch("app.mcp.tools.fileio._check_write_allowed", return_value=""):
        return _run(FileWriteTool().execute(_workspace_path=str(root), **kw))


def test_lint_hints_for_py_not_md(proj):
    from app.utils import script_lint
    script_lint.reset_for_tests()
    r = _write(proj, path="scripts/a.py", content=SCRUB, conversation_id="conv-int-3")
    assert r.get("success") is True and r["lint_hints"][0].startswith("[syspath_scrub] L2: ")
    r = _write(proj, path="notes/a.md", content=SCRUB, conversation_id="conv-int-3")
    assert r.get("success") is True and "lint_hints" not in r
    assert (proj / "notes" / "a.md").read_text() == SCRUB


@pytest.mark.parametrize("target", ["surface_hints", "should_lint", "lint_python"])
def test_lint_exception_never_blocks_a_write(proj, target):
    from app.utils import script_lint
    script_lint.reset_for_tests()

    def boom(*a, **k):
        raise RuntimeError("lint exploded")
    with patch.object(script_lint, target, boom):
        r = _write(proj, path="scripts/b.py", content=SCRUB, conversation_id="conv-int-4")
        assert r.get("success") is True and "lint_hints" not in r
        assert (proj / "scripts" / "b.py").read_text() == SCRUB
        r = _write(proj, path="scripts/b.py", patch="x", content="y", conversation_id="conv-int-4")
        assert r.get("success") is True
        assert '"y" not in p' in (proj / "scripts" / "b.py").read_text()


def test_lint_hints_name_only_registered_tools():
    """A hint is model-facing: it must not tell the model to call a tool that
    slice 1 does not register (dataset_pull is slice 2, §0.4.6)."""
    from app.mcp.builtin_tools import BUILTIN_TOOL_CATEGORIES, get_builtin_tools_for_category
    from app.utils.script_lint import RULES
    registered = set()
    for cat in BUILTIN_TOOL_CATEGORIES:
        for cls in get_builtin_tools_for_category(cat):
            try:
                registered.add(cls().name)
            except Exception:  # noqa: BLE001
                pass
    assert {"analyze", "entity_set_save", "job_start"} <= registered
    named = {(r.id, m) for r in RULES for m in re.findall(r"\b((?:dataset|entity_set|job)_[a-z_]+)", r.message)}
    assert named, "positive control: some hint names a tool"
    missing = sorted((rid, m) for rid, m in named if m not in registered)
    assert missing == [], missing


def test_existing_pythonpath_test_still_passes():
    r = subprocess.run(
        ["python3", "-m", "pytest", "-q", "-p", "no:cacheprovider",
         "tests/test_job_runner.py::test_job_preserves_pythonpath_without_injecting_ziya"],
        cwd=REPO, capture_output=True, text=True, timeout=240)
    assert r.returncode == 0, r.stdout[-2000:]
    assert "3 passed" in r.stdout
