"""The seams of dataset reuse slices B, C and D (design/dataset-reuse.md §9, §11, §12; v3 T1, T3, T12).

Each test crosses a hop: the tool registry, the batch planner's read list,
the job runner's reaper and environment, the shell server's environment,
the v1 HTTP route.  Applied 2026-12-12; they no longer skip, so a missing
hop fails here.
"""
import asyncio
import importlib.util
import json
import os
import sys
import time
from pathlib import Path

import pytest

pd = pytest.importorskip("pandas")
pytest.importorskip("pyarrow")
pytest.importorskip("duckdb")
pytest.importorskip("sqlglot")


DEF = dict(key=["entity", "ts"], time_col="ts", entity_col="entity")


def _run(coro):
    return asyncio.new_event_loop().run_until_complete(coro)


@pytest.fixture
def proj(tmp_path, monkeypatch):
    from app.utils import dataset_catalog
    monkeypatch.setenv("ZIYA_HOME", str(tmp_path / "home"))
    monkeypatch.setenv("HOME", str(tmp_path / "userhome"))
    (tmp_path / "userhome").mkdir()
    dataset_catalog._reset_for_tests()
    root = (tmp_path / "proj").resolve()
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
    dataset_catalog._reset_for_tests()


# ── tools ─────────────────────────────────────────────────────────────────

def test_the_tools_are_registered_and_search_is_a_read():
    from app.mcp.builtin_tools import get_builtin_tools_for_category
    from app.tool_batch import _READ_ONLY_BUILTINS
    names = {t.name for t in get_builtin_tools_for_category("datasets")}
    assert {"dataset_append", "dataset_search", "dataset_list", "analyze"} <= names
    assert "dataset_search" in _READ_ONLY_BUILTINS and "dataset_append" not in _READ_ONLY_BUILTINS


def test_append_then_search_through_the_tools(proj):
    from app.mcp.tools.dataset_reuse_tools import DatasetAppendTool, DatasetSearchTool
    pd.DataFrame({"entity": ["e1", "e2"], "ts": pd.to_datetime(["2026-01-01 00:00", "2026-01-01 01:00"]),
                  "v": [1.0, 2.0]}).to_parquet(proj / "b.parquet")
    r = _run(DatasetAppendTool().execute(
        name="t_minute", path="b.parquet", label="t.minute", _workspace_path=str(proj),
        cover={"t0": "2026-01-01", "t1": "2026-01-02", "entities": ["e1", "e2"]}, **DEF))
    assert r.get("created") is True and r["rows_added"] == 2, r
    s = _run(DatasetSearchTool().execute(label="minute", t0="2026-01-01", t1="2026-01-03",
                                         entities=["e1", "e2"], _workspace_path=str(proj)))
    assert s["hits"][0]["name"] == "t_minute" and s["hits"][0]["covered_fraction"] == 0.5
    bad = _run(DatasetSearchTool().execute(window=["2026-01-01", "2026-01-02"], _workspace_path=str(proj)))
    assert bad["error"] and "window" in bad["message"]
    refused = _run(DatasetAppendTool().execute(name="t_minute", path="/etc/hosts", _workspace_path=str(proj)))
    assert refused["code"] == "path_refused" and "Do not copy" in refused["message"]


def test_remove_absent_through_the_tool_names_a_place_and_true_is_refused(proj):
    """The tool hands the model's remove_absent to the store as it came: true
    is refused, and the place a cover_would_remove refusal names is accepted."""
    from app.mcp.tools.dataset_reuse_tools import DatasetAppendInput, DatasetAppendTool
    day = {"t0": "2026-01-01", "t1": "2026-01-02"}
    recs = [{"entity": e, "ts": "2026-01-01T00:00:00Z", "v": 1.0} for e in ("e1", "e2")]
    call = dict(name="ra", _workspace_path=str(proj))
    r = _run(DatasetAppendTool().execute(records=recs, cover={**day, "entities": ["e1", "e2"]},
                                         **call, **DEF))
    assert r.get("created") is True, r
    blind = _run(DatasetAppendTool().execute(records=recs[:1], cover={**day, "entities": ["e1", "e2"]},
                                             remove_absent=True, **call))
    assert blind["error"] and blind["code"] == "bad_remove_absent", blind
    guarded = _run(DatasetAppendTool().execute(records=recs[:1], cover={**day, "entities": ["e1", "e2"]},
                                               **call))
    assert guarded["code"] == "cover_would_remove", guarded
    assert guarded["remove_absent"] == [
        {"t0": "2026-01-01T00:00:00Z", "t1": "2026-01-02T00:00:00Z", "entities": ["e2"]}]
    done = _run(DatasetAppendTool().execute(records=recs[:1], cover={**day, "entities": ["e1", "e2"]},
                                            remove_absent=guarded["remove_absent"], **call))
    assert done.get("rows_removed") == 1 and done["row_count"] == 1, done
    # The schema the model is shown no longer offers a flag.
    schema = DatasetAppendInput.model_json_schema()["properties"]["remove_absent"]
    assert "boolean" not in json.dumps(schema), schema


def test_inside_a_card_with_a_cwd_the_tool_keys_on_the_card_root(proj):
    from app.context import reset_ledger_root, set_ledger_root
    from app.mcp.tools.dataset_reuse_tools import DatasetAppendTool
    from app.utils import dataset_keyed as K
    sub = proj / "sub"
    sub.mkdir()
    token = set_ledger_root(str(proj))
    try:
        r = _run(DatasetAppendTool().execute(name="t", records=[{"k": 1}], key=["k"],
                                             _workspace_path=str(sub)))
    finally:
        reset_ledger_root(token)
    assert r.get("created"), r
    assert K.find(str(proj), "t") is not None and K.find(str(sub), "t") is None


# ── jobs: outputs become datasets, the environment (T1, T3, T12) ──────────

def _job(**kw):
    from app.mcp.tools.job_tools import JobStartTool
    return _run(JobStartTool().execute(**kw))


# Writes under .ziya/work: declared outputs must be writable under the
# default policy, and the hint walks .ziya/ (models keep their work there).
GEN = ("import os, sys, pandas as pd\n"
       "day = sys.argv[1]\n"
       "os.makedirs('.ziya/work', exist_ok=True)\n"
       "df = pd.DataFrame({'entity': ['e1', 'e2'], 'ts': pd.to_datetime([day, day]), 'value': [1.0, 2.0]})\n"
       "df.to_parquet(f'.ziya/work/out_{day}.parquet', index=False)\n"
       "df.to_csv('.ziya/work/undeclared.csv', index=False)\n"
       "print(sorted(k for k in os.environ if k.startswith('ZIYA_DATA')))\n"
       "import ziya_dataset_client\n"
       "print('client', ziya_dataset_client.__file__)\n")


def test_t1_a_declared_output_is_a_dataset_in_the_job_result(proj):
    from app.utils import dataset_store as ds
    from app.utils.analytics.analyze import run_analyze
    (proj / "scripts").mkdir()
    (proj / "scripts" / "gen.py").write_text(GEN)
    r = _job(command="python3 scripts/gen.py 2026-01-01", outputs=[".ziya/work/out_2026-01-01.parquet"],
             wait_s=60, inherit_env=True, conversation_id="conv-t1")
    assert r.get("exit_code") == 0, r
    assert "['ZIYA_DATASET_URL']" in r["tail"]                       # T3, a job
    assert "client " in r["tail"] and "dataset_client" in r["tail"]
    assert r["registration"] == "done", r
    (d,) = r["datasets"]
    meta = ds.load_meta(d["id"])
    assert meta["source"]["kind"] == "job" and meta["source"]["job_id"] == r["job_id"]
    out = run_analyze(sql=f"SELECT count(*) AS n FROM {d['id']}", resolve_path=lambda p: proj / p,
                      project_root=str(proj))
    assert out.get("rows") == [{"n": 2}], out
    assert r["output_hint"]["paths"] == [".ziya/work/undeclared.csv"]          # T12


def test_t1_registration_happens_with_no_waiter(proj):
    (proj / "scripts").mkdir()
    (proj / "scripts" / "gen.py").write_text(GEN)
    r = _job(command="python3 scripts/gen.py 2026-01-02", outputs=[".ziya/work/out_2026-01-02.parquet"],
             inherit_env=True, conversation_id="conv-t1b")
    job_json = proj / ".ziya" / "jobs" / r["job_id"] / "job.json"
    deadline = time.time() + 60
    while time.time() < deadline:
        meta = json.loads(job_json.read_text())
        if meta.get("registration") == "done":
            break
        time.sleep(0.2)
    assert meta.get("registration") == "done" and meta["datasets"][0]["row_count"] == 2, meta
    assert meta.get("obs_id")


def test_t3_the_shell_tool_gets_the_variable_and_the_client(tmp_path, monkeypatch):
    monkeypatch.setenv("ZIYA_HOME", str(tmp_path / "home"))
    from app.mcp_servers import shell_server as ss
    from app.utils.evidence.scope import build_envelope
    root = tmp_path / "proj"
    root.mkdir()
    token = ss._LEDGER_SCOPE.set(build_envelope(str(root), "c1"))
    try:
        env = ss._clean_child_env()
    finally:
        ss._LEDGER_SCOPE.reset(token)
    assert env["ZIYA_DATASET_URL"].endswith("/api/datasets/v1")
    from app.utils.dataset_api import client_dir
    assert env["PYTHONPATH"].split(os.pathsep)[-1] == client_dir()


def test_a_job_token_names_its_job_and_lasts_its_runtime(proj):
    from app.jobs import policy
    from app.utils.evidence import scope
    env = policy.child_env({}, project_root=str(proj), cwd=str(proj), job_id="job_q",
                           conversation_id="c1", max_runtime_s=20 * 3600)
    payload = scope.verify(env["ZIYA_LEDGER_SCOPE"])
    assert payload["job_id"] == "job_q" and payload["exp"] - time.time() > 20 * 3600
    assert env["ZIYA_DATASET_URL"].endswith("/api/datasets/v1")


# ── the v1 route ──────────────────────────────────────────────────────────

def test_the_v1_route(proj):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    # Mounted by the dataset router, ahead of /{dataset_id}: no other module
    # includes it, so the committed route cannot depend on app/server.py.
    from app.routes.dataset_routes import router
    from app.utils.evidence import scope
    app = FastAPI()
    app.include_router(router)
    c = TestClient(app)
    server = (Path(__file__).resolve().parent.parent / "app" / "server.py").read_text()
    assert "datasets_v1" not in server, "app/server.py mounts the v1 router a second time"
    assert c.get("/api/datasets/ds_0000000000000000").status_code == 404     # the id route still answers
    h = {scope.HEADER: scope.issue(str(proj), {"conversation_id": "c1"})}
    r = c.post("/api/datasets/v1/append", headers=h,
               json={"name": "t", "records": [{"k": 1}], "key": ["k"]})
    assert r.status_code == 200 and r.json()["protocol"] == 1 and r.json()["created"] is True, r.text
    r = c.post("/api/datasets/v1/append", headers=h, content=b"{not json")
    assert r.status_code == 400 and r.json()["error"]["code"] == "bad_request"
    r = c.post("/api/datasets/v1/missing", json={"name": "t"})
    assert r.status_code == 401 and r.json()["error"]["code"] == "bad_token"
    r = c.post("/api/datasets/v1/append", headers=h, json={"name": "t", "records": [{"k": "x"}]})
    assert r.status_code == 409 and r.json()["error"]["code"] == "columns_differ"
    r = c.get("/api/datasets/v1/entity-sets", headers=h)
    assert r.status_code == 200 and r.json()["entity_sets"] == []
