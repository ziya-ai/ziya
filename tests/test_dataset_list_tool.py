"""``dataset_list`` and ``entity_set_list`` through the tool surface and the
route (design/dataset-reuse.md §5, §10, §14; request v3 T2).

    model call -> execute_single_tool -> DirectMCPTool -> DatasetListTool
               -> dataset_catalog.query -> the store

The catalogue itself is tested in tests/test_dataset_catalog.py.  These
tests need the slice A change to ``app/mcp/tools/dataset_tools.py``,
``app/mcp/builtin_tools.py``, ``app/tool_batch.py`` and
``app/routes/dataset_routes.py`` (design/dataset-reuse.md §20); until it is
applied they are skipped with that reason, not failed.
"""
import asyncio
import json
import os
import time
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

os.environ.setdefault("ZIYA_TESTING", "1")

from app.mcp.tools import dataset_tools as dt  # noqa: E402
from app.utils import dataset_catalog as cat  # noqa: E402
from app.utils import dataset_store as ds  # noqa: E402
from app.utils import entity_sets as es  # noqa: E402

PATCHED = "name_contains" in dt.DatasetListInput.model_fields
pytestmark = pytest.mark.skipif(
    not PATCHED, reason="needs the slice A diff to app/mcp/tools/dataset_tools.py "
                        "(design/dataset-reuse.md §20)")

CONV = "conv-list"


@pytest.fixture
def home(tmp_path, monkeypatch):
    monkeypatch.setenv("ZIYA_HOME", str(tmp_path / "home"))
    cat._reset_for_tests()
    yield ds.store_root()
    cat._reset_for_tests()


@pytest.fixture
def proj(tmp_path, home):
    root = tmp_path / "proj"
    root.mkdir()
    return root


@pytest.fixture
def other(tmp_path, home):
    root = tmp_path / "other"
    root.mkdir()
    return root


_seq = [0]


def hand_written(store, *, name, project_root, columns=("entity", "ts", "value"),
                 conversation_id=None, kind="job", created_at=None):
    _seq[0] += 1
    dataset_id = "ds_%016x" % (0xA000 + _seq[0])
    d = store / dataset_id
    d.mkdir()
    (d / "meta.json").write_text(json.dumps({
        "id": dataset_id, "name": name, "created_at": created_at or (1_700_000_000 + _seq[0]),
        "source": {"kind": kind}, "project_root": str(project_root),
        "conversation_id": conversation_id, "row_count": 3,
        "columns": [{"name": c} for c in columns], "storage": "parquet"}))
    return dataset_id


def run(coro):
    return asyncio.get_event_loop_policy().new_event_loop().run_until_complete(coro)


def call(tool, root, **kw):
    return run(tool().execute(_workspace_path=str(root), **kw))


def _ctx(root, name, args, tools):
    from app.mcp.enhanced_tools import DirectMCPTool
    from app.tool_execution import ToolExecContext
    manager = MagicMock()
    manager._exceeds_turn_ceiling = lambda *_: False
    manager._is_repetitive_call = lambda *_: False
    executor = SimpleNamespace(
        _format_tool_result=lambda n, text, a: text,
        _infer_syntax_hint=lambda n, a: "json",
        _get_tool_header=lambda n, a: n,
    )
    return ToolExecContext(
        tool_id="tc-list", tool_name=name, actual_tool_name=name,
        args=dict(args), all_tools=[DirectMCPTool(t()) for t in tools],
        internal_tool_names=set(), mcp_manager=manager, project_root=str(root),
        conversation_id=CONV, conversation=[], recent_commands=[],
        inter_tool_delay={'current': 0.0, 'min': 0.0, 'max': 1, 'decay_factor': 0.6,
                          'growth_factor': 2.5, 'last_was_throttled': False},
        iteration_start_time=0, track_yield_fn=lambda x: x,
        drain_feedback_fn=lambda: [], executor=executor,
    )


async def _model_text(root, name, args) -> str:
    """What the model receives for one call, through the real execution path."""
    from app.tool_execution import execute_single_tool
    events = []

    async def pull():
        ctx = _ctx(root, name, args, (dt.DatasetListTool, dt.EntitySetListTool))
        async for ev in execute_single_tool(ctx):
            events.append(ev)
    await asyncio.wait_for(pull(), 60)
    model = [e for e in events if e.get("type") == "tool_result_for_model"]
    assert model, f"no tool_result_for_model event: {[e.get('type') for e in events]}"
    return json.dumps(model[-1])


# ── request v3, T2 ────────────────────────────────────────────────────────

def test_t2_five_entries_a_total_and_under_20_kb(home, proj, other):
    wide = tuple(f"column_{i:03d}_with_a_long_descriptive_name" for i in range(120))
    for i in range(900):
        hand_written(home, name=f"out_2026-{i:04d}.parquet" if i % 3 == 0 else f"other-{i}.csv",
                     project_root=proj if i % 2 else other, columns=wide)
    out = call(dt.DatasetListTool, proj, name_contains="out_2026", limit=5)
    assert out.get("error") is None, out
    assert out["count"] == 5 and len(out["datasets"]) == 5 and out["total"] == 150
    assert all("out_2026" in d["name"] for d in out["datasets"])
    assert out["filters"] == {"project": "this project", "name_contains": "out_2026"}
    assert out["next_offset"] == 5
    assert len(json.dumps(out)) < 20_000
    # The call exactly as the request wrote it is refused, not answered with everything.
    as_written = call(dt.DatasetListTool, proj, name="out_2026", limit=5)
    assert as_written["error"] is True and "name" in as_written["message"]
    assert "name_contains" in as_written["message"]


@pytest.mark.asyncio
async def test_t2_through_the_execution_path_the_model_gets_one_small_page(home, proj, other):
    for i in range(400):
        hand_written(home, name=f"out_2026-{i:04d}.parquet", project_root=proj)
    text = await _model_text(proj, "dataset_list", {"name_contains": "out_2026", "limit": 5})
    assert len(text) < 20_000
    assert text.count("ds_") >= 5 and "400" in text and "next_offset" in text
    assert "does not take" not in text            # the executor's own conversation_id is not an argument


# ── scope ─────────────────────────────────────────────────────────────────

def test_the_listing_is_of_this_project_unless_asked_otherwise(home, proj, other):
    mine = hand_written(home, name="mine", project_root=proj)
    theirs = hand_written(home, name="theirs", project_root=other)
    here = call(dt.DatasetListTool, proj)
    assert [d["id"] for d in here["datasets"]] == [mine] and here["total"] == 1
    everywhere = call(dt.DatasetListTool, proj, all_projects=True)
    assert {d["id"] for d in everywhere["datasets"]} == {mine, theirs}
    assert everywhere["filters"]["project"] == "all projects"
    assert here["datasets"][0]["vega_data"] == {"url": f"ziya://dataset/{mine}"}


@pytest.mark.asyncio
async def test_conversation_current_is_the_calling_conversation(home, proj):
    mine = hand_written(home, name="made here", project_root=proj, conversation_id=CONV)
    hand_written(home, name="made elsewhere", project_root=proj, conversation_id="conv-other")
    hand_written(home, name="unscoped", project_root=proj)
    text = await _model_text(proj, "dataset_list", {"conversation": "current"})
    assert mine in text and "made elsewhere" not in text and "unscoped" not in text
    whole = await _model_text(proj, "dataset_list", {})          # default: the whole project
    assert "made elsewhere" in whole and "unscoped" in whole
    by_id = await dt.DatasetListTool().execute(_workspace_path=str(proj), conversation="conv-other")
    assert [d["name"] for d in by_id["datasets"]] == ["made elsewhere"]
    assert by_id["filters"]["conversation"] == "conv-other"


def test_filters_reach_the_catalogue(home, proj):
    hand_written(home, name="a.parquet", project_root=proj, columns=("host", "cpu"), kind="job")
    hand_written(home, name="b.csv", project_root=proj, columns=("host", "mem"), kind="file")
    hand_written(home, name="analyze result", project_root=proj, columns=("host",), kind="analyze")
    ls = lambda **kw: [d["name"] for d in call(dt.DatasetListTool, proj, **kw)["datasets"]]  # noqa: E731
    assert ls(columns=["host", "cpu"]) == ["a.parquet"]
    assert ls(kind="analyze") == ["analyze result"]
    assert ls(label="analyze") == ["analyze result"]
    assert ls(since_days=1) == []                                 # the fixtures are dated 2023
    hand_written(home, name="fresh", project_root=proj, created_at=time.time() - 3600)
    assert ls(since_days=1) == ["fresh"]
    assert ls(limit=1, offset=1) == ["analyze result"]
    assert call(dt.DatasetListTool, proj, limit=0)["datasets"] == []


@pytest.mark.parametrize("kw,needle", [
    ({"all_conversations": True}, "conversation='current'"),
    ({"name": "x"}, "name_contains"),
    ({"since": 3}, "since_days"),
    ({"kind": "table"}, "kind must be one of"),
    ({"columns": "host"}, "list of column names"),
    ({"since_days": -1}, "Bad arguments"),
])
def test_arguments_it_does_not_have_are_refused_and_say_what_to_send(home, proj, kw, needle):
    hand_written(home, name="x", project_root=proj)
    out = call(dt.DatasetListTool, proj, **kw)
    assert out.get("error") is True and needle in out["message"], out
    assert call(dt.DatasetListTool, proj)["total"] == 1           # control: the plain call works


# ── inside a Task Card block with scope.cwd ───────────────────────────────

def test_a_block_with_a_sub_directory_workspace_sees_the_cards_project(home, proj):
    from app.context import reset_ledger_root, set_ledger_root
    sub = proj / "lanes" / "a"
    sub.mkdir(parents=True)
    token = set_ledger_root(str(proj))                            # what the task executor sets
    try:
        saved = call(dt.EntitySetSaveTool, sub, name="hosts", ids=["h1", "h2"])
        assert saved.get("ref") == "@hosts@v1", saved
        reg = call(dt.DatasetRegisterTool, sub, records=[{"a": 1}], name="from the lane")
        assert reg.get("id"), reg
        # analyze: a relative path is still the lane's (the workspace), while the
        # entity set and the result belong to the card's project.
        (sub / "rows.csv").write_text("host,n\nh1,1\nh2,2\nh3,3\n")
        res = call(dt.AnalyzeTool, sub, inputs={"r": "rows.csv", "s": "@hosts"},
                   sql="SELECT sum(n) AS n FROM r WHERE host IN (SELECT id FROM s)")
        assert res.get("rows") == [{"n": 3}], res
        assert ds.load_meta(res["id"])["project_key"] == es.project_key(str(proj))
    finally:
        reset_ledger_root(token)
    # From the project's own workspace, outside the card, both are there.
    assert call(dt.EntitySetGetTool, proj, name="hosts")["ids"] == ["h1", "h2"]
    assert [s["name"] for s in call(dt.EntitySetListTool, proj)["entity_sets"]] == ["hosts"]
    assert [d["name"] for d in call(dt.DatasetListTool, proj, kind="records")["datasets"]] == ["from the lane"]
    assert call(dt.DatasetListTool, proj, kind="analyze")["total"] == 1
    assert ds.load_meta(reg["id"])["project_key"] == es.project_key(str(proj))
    # Control: with no card the sub-directory is a project of its own.
    assert call(dt.DatasetListTool, sub)["total"] == 0
    assert call(dt.EntitySetListTool, sub)["entity_sets"] == []


# ── entity_set_list ───────────────────────────────────────────────────────

def test_entity_set_list_pages_names_and_never_returns_ids(home, proj):
    es.save(str(proj), "hosts_east", ["h1", "h2"])
    es.save(str(proj), "hosts_east", ["h1", "h2", "h3"])
    es.save(str(proj), "hosts_west", ["h9"], kind="host", note="west of the river")
    es.save(str(proj), "tenants", ["t1"])
    out = call(dt.EntitySetListTool, proj)
    assert out["total"] == 3 and out["count"] == 3 and "next_offset" not in out
    by = {s["name"]: s for s in out["entity_sets"]}
    assert by["hosts_east"]["version"] == 2 and by["hosts_east"]["n"] == 3
    assert by["hosts_east"]["ref"] == "@hosts_east@v2" and by["hosts_east"]["versions"] == [1, 2]
    assert by["hosts_west"]["kind"] == "host" and by["hosts_west"]["note"] == "west of the river"
    assert all("ids" not in s for s in out["entity_sets"])
    page = call(dt.EntitySetListTool, proj, name_contains="hosts", limit=1)
    assert [s["name"] for s in page["entity_sets"]] == ["hosts_east"]
    assert page["total"] == 2 and page["next_offset"] == 1
    refused = call(dt.EntitySetListTool, proj, kind="host")
    assert refused["error"] is True and "kind" in refused["message"]


@pytest.mark.asyncio
async def test_entity_set_list_through_the_execution_path(home, proj):
    es.save(str(proj), "hosts", ["h1", "h2"])
    text = await _model_text(proj, "entity_set_list", {})
    assert "@hosts@v1" in text and "h2" not in text and "does not take" not in text


def test_dataset_list_no_longer_carries_entity_sets(home, proj):
    es.save(str(proj), "hosts", ["h1"])
    out = call(dt.DatasetListTool, proj)
    assert "entity_sets" not in out and "entity_set_list" in dt.DatasetListTool().description


# ── registration and the batch planner ────────────────────────────────────

def test_both_tools_are_registered_described_and_read_only_for_the_planner():
    from app.mcp.builtin_tools import get_builtin_tools_for_category
    from app.tool_batch import _READ_ONLY_BUILTINS
    names = {t().name for t in get_builtin_tools_for_category("datasets")}
    assert {"dataset_list", "entity_set_list", "entity_set_get", "entity_set_save"} <= names
    assert {"dataset_list", "entity_set_list", "entity_set_get"} <= _READ_ONLY_BUILTINS
    assert "entity_set_save" not in _READ_ONLY_BUILTINS           # a write stays a barrier
    schema = dt.DatasetListInput.model_json_schema()["properties"]
    assert "conversation" in schema and "conversation_id" not in schema   # the executor owns that name
    assert "all_conversations" not in schema


# ── the route ─────────────────────────────────────────────────────────────

def test_the_route_pages_filters_and_counts(home, proj, other):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from app.routes.dataset_routes import router
    for i in range(120):
        hand_written(home, name=f"out_2026-{i:03d}.parquet" if i % 2 else f"other-{i}",
                     project_root=proj if i % 3 else other, conversation_id=f"c{i % 4}")
    app = FastAPI()
    app.include_router(router)
    c = TestClient(app)
    r = c.get("/api/datasets")
    assert r.status_code == 200
    body = r.json()
    assert body["total"] == 120 and body["count"] == 50 and len(body["datasets"]) == 50   # a page, not all
    r = c.get("/api/datasets", params={"name_contains": "out_2026", "limit": 5})
    body = r.json()
    assert body["count"] == 5 and body["total"] == 60
    assert all("out_2026" in d["name"] for d in body["datasets"]) and len(r.content) < 20_000
    scoped = c.get("/api/datasets", params={"project_root": str(proj), "limit": 500}).json()
    assert scoped["total"] == 80
    conv = c.get("/api/datasets", params={"conversation_id": "c1", "limit": 500}).json()
    assert conv["total"] == 30
    cols = c.get("/api/datasets", params={"columns": "entity, ts", "limit": 1}).json()
    assert cols["total"] == 120 and cols["count"] == 1
    assert c.get("/api/datasets", params={"kind": "table"}).status_code == 422
    assert c.get("/api/datasets", params={"limit": 100000}).status_code == 422
