"""Acceptance criteria for data-reuse slice 1 (design/data-reuse-spec.md §10.2,
as amended by §0.4.3 / §0.4.6; design/data-reuse-endemic.md §5).

Slice 1 covers AC 4 and AC 5 fully and the 'cache size per owner is visible'
half of AC 3.  AC 1, 2, 3 (nocache half) and 6 need slice 2 (dataset_pull,
dataset_find, the sink) and are not tested here.  Also covered: entity sets
used as '@name' in analyze, and the config_from_source lint hint.

Everything is driven through the tool classes' execute() and real managed jobs.
"""
import asyncio
import json
import os
import shutil
from pathlib import Path
from unittest.mock import patch

import pytest

os.environ.setdefault("ZIYA_TESTING", "1")

REPO = Path(__file__).resolve().parent.parent
PROBE = REPO / "tests" / "fixtures" / "env_probe.py"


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


def _job_output(job_id):
    from app.mcp.tools import job_tools
    page = _run(job_tools.JobReadTool().execute(job_id=job_id, max_records=500))
    return "".join(x.get("text", "") for x in page["records"] if x.get("t") == "output")


def _probe_result(job_id):
    lines = [l for l in _job_output(job_id).splitlines() if l.startswith("ENV_PROBE=")]
    assert len(lines) == 1, _job_output(job_id)
    return json.loads(lines[0][len("ENV_PROBE="):])


# -- AC 4: job_start of a plain `python3 script.py` needs no sys.path scrub ------------

def _pkg_root():
    # Computed in the test process (D-60): the directory that holds the app package.
    import app
    return os.path.dirname(os.path.dirname(os.path.realpath(app.__file__)))


def _start_probe(root, **kw):
    from app.jobs.policy import ziya_private_prefix
    from app.mcp.tools.job_tools import JobStartTool
    dest = root / "tests" / "fixtures"
    dest.mkdir(parents=True, exist_ok=True)
    shutil.copy(PROBE, dest / "env_probe.py")
    cmd = f"python3 tests/fixtures/env_probe.py '{_pkg_root()}'"
    prefix = ziya_private_prefix()
    if prefix:
        cmd += f" '{prefix}'"
    return _run(JobStartTool().execute(command=cmd, wait_s=30, conversation_id="conv-ac4", **kw))


def test_fixture_has_no_syspath_scrub():
    src = PROBE.read_text()
    assert "import app" in src and "sys.path" in src  # positive: it inspects sys.path
    assert "sys.path[:]" not in src and "sys.path.remove" not in src and "sys.path =" not in src


def test_ac4_plain_python_job_has_clean_sys_path(proj, monkeypatch):
    r = _pkg_root()
    # The server's own environment carries Ziya's package root (the leak to guard against).
    monkeypatch.setenv("PYTHONPATH", r)
    res = _start_probe(proj)
    assert res["ok"] is True and res["exit_code"] == 0, (res, _job_output(res["job_id"]))
    out = _probe_result(res["job_id"])
    assert out["ok"] is True and out["problems"] == []


def test_ac4_unrelated_app_package_is_allowed(proj, monkeypatch, tmp_path):
    fake = tmp_path / "fakepkgs"
    (fake / "app").mkdir(parents=True)
    (fake / "app" / "__init__.py").write_text("FAKE = True\n")
    monkeypatch.setenv("PYTHONPATH", str(fake))
    res = _start_probe(proj)
    assert res["ok"] is True and res["exit_code"] == 0, (res, _job_output(res["job_id"]))
    out = _probe_result(res["job_id"])
    assert out["ok"] is True
    assert out["app_file"] and os.path.realpath(out["app_file"]).startswith(os.path.realpath(str(fake)))


def test_ac4_probe_discriminates_a_leak_with_inherit_env(proj, monkeypatch):
    """Negative control (D-60): R injected and inherit_env=True -> the probe fails."""
    monkeypatch.setenv("PYTHONPATH", _pkg_root())
    res = _start_probe(proj, inherit_env=True)
    assert res["ok"] is True and res["exit_code"] == 1, (res, _job_output(res["job_id"]))
    out = _probe_result(res["job_id"])
    assert out["ok"] is False and any("package root" in p for p in out["problems"])


# -- AC 5: the bin -> leg join exists once, and each caller names its rule ------------

def test_ac5_interval_join_defined_once_in_macros():
    from app.utils.analytics.primitives import MACROS
    n = sum(m.count("CREATE MACRO interval_join(") for m in MACROS)
    assert n == 1
    assert sum("CREATE MACRO asof_join(" in m for m in MACROS) == 1  # positive control: scan works


def test_ac5_no_searchsorted_join_under_app():
    seen, hits = 0, []
    for base in (REPO / "app", REPO / "tests" / "fixtures"):
        for p in base.rglob("*.py"):
            seen += 1
            if "searchsorted" in p.read_text(errors="replace"):
                hits.append(str(p.relative_to(REPO)))
    assert seen > 50 and (REPO / "app/utils/analytics/primitives.py").exists()
    assert hits == []


def _analyze(root, **kw):
    from app.mcp.tools.dataset_tools import AnalyzeTool
    return _run(AnalyzeTool().execute(_workspace_path=str(root), **kw))


def test_ac5_two_callers_different_priority_rules(proj):
    pytest.importorskip("duckdb")
    from app.utils import dataset_store as ds
    reg = lambda recs: ds.register_dataset(records=recs, project_root=str(proj))["id"]  # noqa: E731
    bins = reg([{"tiid": "a", "w": 5}])
    # Ambiguous: both legs have the same entity, start and end and contain w=5.
    legs = reg([{"tiid": "a", "s": 0, "e": 10, "leg": "X", "rank_a": 1, "rank_b": 2},
                {"tiid": "a", "s": 0, "e": 10, "leg": "Y", "rank_a": 2, "rank_b": 1}])
    q = "SELECT w, iv.leg AS leg, n_matches, ambiguous FROM interval_join(b, l, 'tiid', 'w', 's', 'e'{})"
    plain = _analyze(proj, sql=q.format(""), inputs={"b": bins, "l": legs})
    assert plain.get("rows") and plain["rows"][0]["ambiguous"] is True, plain  # fixture really is ambiguous
    a = _analyze(proj, sql=q.format(", priority := 'rank_a'"), inputs={"b": bins, "l": legs})
    b = _analyze(proj, sql=q.format(", priority := 'rank_b'"), inputs={"b": bins, "l": legs})
    # The largest priority wins: rank_a is largest for Y, rank_b for X.
    assert a.get("rows") == [{"w": 5, "leg": "Y", "n_matches": 2, "ambiguous": False}], a
    assert b.get("rows") == [{"w": 5, "leg": "X", "n_matches": 2, "ambiguous": False}], b


# -- AC 3 (half): cache size per owner is visible ------------------------------------

def test_ac3_cache_status_lists_conversation_owner(proj):
    from app.mcp.tools.job_tools import CacheStatusTool, JobStartTool
    before = _run(CacheStatusTool().execute(_workspace_path=str(proj)))
    assert before["ok"] is True
    assert not [o for o in before["owners"] if o["owner"] == "conv:conv-ac3" and o["files"]]
    # A plain script that fills its owner's cache dir (inline `-c` writes are refused by policy).
    (proj / "scripts").mkdir(exist_ok=True)
    (proj / "scripts" / "fill_cache.py").write_text(
        "import os\n"
        "with open(os.path.join(os.environ['ZIYA_CACHE_DIR'], 'blob.bin'), 'wb') as f:\n"
        "    f.write(b'x' * 4096)\n")
    cmd = "python3 scripts/fill_cache.py"
    res = _run(JobStartTool().execute(command=cmd, wait_s=30, conversation_id="conv-ac3"))
    assert res.get("ok") is True and res.get("exit_code") == 0, res
    st = _run(CacheStatusTool().execute(_workspace_path=str(proj)))
    assert st["ok"] is True, st
    mine = [o for o in st["owners"] if o["owner"] == "conv:conv-ac3"]
    assert len(mine) == 1, st
    assert mine[0]["bytes"] >= 4096 and mine[0]["files"] >= 1 and mine[0]["purgeable"] is True
    assert st["total_bytes"] >= mine[0]["bytes"]
    # Owner filter narrows to that owner; another owner's glob does not list it.
    other = _run(CacheStatusTool().execute(_workspace_path=str(proj), owner="run:*"))
    assert other["ok"] is True and all(o["owner"] != "conv:conv-ac3" for o in other["owners"])


# -- Entity sets: a saved roster used as '@name' in analyze -----------------------------

def test_entity_set_roster_filters_analyze_query(proj):
    pytest.importorskip("duckdb")
    from app.utils import dataset_store as ds
    from app.mcp.tools.dataset_tools import EntitySetSaveTool
    dsid = ds.register_dataset(records=[{"host": h, "n": i} for i, h in enumerate(["h1", "h2", "h3", "h4"], 1)],
                               project_root=str(proj))["id"]
    saved = _run(EntitySetSaveTool().execute(_workspace_path=str(proj), name="roster", ids=["h2", "h4", "h9"]))
    assert saved.get("ref") == "@roster@v1", saved
    out = _analyze(proj, sql="SELECT host, n FROM d WHERE host IN (SELECT id FROM r) ORDER BY host",
                   inputs={"d": dsid, "r": "@roster"})
    assert out.get("rows") == [{"host": "h2", "n": 2}, {"host": "h4", "n": 4}], out
    hosts = {r["host"] for r in out["rows"]}
    assert "h1" not in hosts and "h3" not in hosts


# -- Lint: config parsed from another script ----------------------------------------------

def _write(root, **kw):
    from app.mcp.tools.fileio import FileWriteTool
    with patch("app.mcp.tools.fileio._check_write_allowed", return_value=""):
        return _run(FileWriteTool().execute(_workspace_path=str(root), **kw))


def test_lint_config_from_source_hint(proj):
    from app.utils import script_lint
    script_lint.reset_for_tests()
    bad = 'hosts = open("x.py").read().split("HOSTS = ")[1]\nprint(hosts)\n'
    r = _write(proj, path="scripts/cfg.py", content=bad, conversation_id="conv-ac-lint")
    assert r.get("success") is True, r
    hints = r.get("lint_hints") or []
    assert any(h.startswith("[config_from_source] L1: ") and "entity_set_save" in h for h in hints), r
    assert (proj / "scripts" / "cfg.py").read_text() == bad  # advisory, not a block
    good = 'import json\nhosts = json.load(open("hosts.json"))\nprint(hosts)\n'
    r = _write(proj, path="scripts/cfg2.py", content=good, conversation_id="conv-ac-lint")
    assert r.get("success") is True and "lint_hints" not in r, r
