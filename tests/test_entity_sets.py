"""H5 slice 1: named entity sets (design/data-reuse-spec.md §5, C16, §0.4.6).

Store semantics against ``app.utils.entity_sets`` directly; the tools and
``analyze`` inputs through the real execution path
(execute_single_tool -> DirectMCPTool -> tool.execute), asserting on what
the model receives and what lineage is stored.
"""
import asyncio
import json
import os
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from app.utils import dataset_store as ds
from app.utils import entity_sets as es


@pytest.fixture
def home(tmp_path, monkeypatch):
    monkeypatch.setenv("ZIYA_HOME", str(tmp_path / "home"))
    return tmp_path / "home"


@pytest.fixture
def proj(tmp_path, home):
    root = tmp_path / "proj"
    root.mkdir()
    (root / "events.csv").write_text("host,n\nh1,1\nh2,2\nh3,4\n007,8\n")
    return root


def _set_dir(root, name):
    return ds.store_root() / "entity_sets" / es.project_key(root) / name


# -- validation ---------------------------------------------------------------------

@pytest.mark.parametrize("bad", ["Hosts", "1hosts", "a" * 65, "@hosts", "ho-sts", "", "ho sts"])
def test_bad_names_refused(proj, bad):
    with pytest.raises(es.EntitySetError):
        es.save(proj, bad, ["a"])
    assert not (ds.store_root() / "entity_sets").exists() or es.list_sets(proj) == []


def test_good_name_and_kind_accepted(proj):
    out = es.save(proj, "a" + "b" * 63, ["x"], kind="host_id")
    assert out["version"] == 1 and out["kind"] == "host_id" and out["ref"] == f"@a{'b' * 63}@v1"


@pytest.mark.parametrize("ids", [[], [""], ["  "], [True], [1.5], [None], [["a"]], "abc"])
def test_bad_ids_refused(proj, ids):
    with pytest.raises(es.EntitySetError):
        es.save(proj, "hosts", ids)
    assert es.list_sets(proj) == []


@pytest.mark.parametrize("kind", ["Host", "host1", "", "x" * 33])
def test_bad_kind_refused(proj, kind):
    with pytest.raises(es.EntitySetError):
        es.save(proj, "hosts", ["a"], kind=kind)


def test_ref_re():
    assert es.REF_RE.match("@hosts").groups() == ("hosts", None)
    assert es.REF_RE.match("@hosts@v12").groups() == ("hosts", "12")
    for bad in ("hosts", "@Hosts", "@hosts@12", "@hosts@v", "@1x"):
        assert not es.REF_RE.match(bad), bad


# -- versioning ---------------------------------------------------------------------

def test_versions_are_sorted_unique_strings_and_sha(proj):
    out = es.save(proj, "hosts", ["h2", "h1", "h2", 7], note="first")
    assert out["version"] == 1 and out["n"] == 3 and out["unchanged"] is False
    rec = es.get(proj, "hosts")
    assert rec["ids"] == ["7", "h1", "h2"]
    import hashlib
    assert rec["sha256"] == hashlib.sha256(b"7\nh1\nh2").hexdigest() == out["sha256"]
    assert rec["supersedes"] is None and rec["note"] == "first"
    assert rec["project_root"] == os.path.realpath(proj)


def test_new_version_supersedes_and_old_stays_readable(proj):
    es.save(proj, "hosts", ["h1", "h2"])
    v2 = es.save(proj, "hosts", ["h1", "h2", "h3"])
    assert v2["version"] == 2 and v2["supersedes"] == 1 and v2["ref"] == "@hosts@v2"
    assert es.get(proj, "hosts")["ids"] == ["h1", "h2", "h3"]
    assert es.get(proj, "hosts", 1)["ids"] == ["h1", "h2"]
    assert es.get(proj, "@hosts@v1")["ids"] == ["h1", "h2"]
    assert es.get(proj, "@hosts")["version"] == 2
    assert es.get(proj, "hosts")["versions"] == [1, 2]
    with pytest.raises(es.EntitySetError, match="no version 3"):
        es.get(proj, "hosts", 3)
    with pytest.raises(es.EntitySetError, match="pins v1"):
        es.get(proj, "@hosts@v1", 2)


def test_identical_save_returns_unchanged(proj):
    first = es.save(proj, "hosts", ["h1", "h2"])
    again = es.save(proj, "hosts", ["h2", "h1", "h1"])
    assert again["unchanged"] is True and again["version"] == 1
    assert again["sha256"] == first["sha256"]
    assert sorted(p.name for p in _set_dir(proj, "hosts").glob("v*.json")) == ["v1.json"]
    # A real change does create a version (positive control).
    changed = es.save(proj, "hosts", ["h1", "h2"], note="now with a note")
    assert changed["unchanged"] is False and changed["version"] == 2


# -- immutability -------------------------------------------------------------------

def test_second_writer_of_same_version_fails(proj):
    es.save(proj, "hosts", ["h1"])
    path = _set_dir(proj, "hosts") / "v1.json"
    before = path.read_bytes()
    with pytest.raises(FileExistsError):
        es._write_version_exclusive(path, {"name": "hosts", "version": 1, "ids": ["evil"]})
    assert path.read_bytes() == before
    assert not [p for p in path.parent.iterdir() if ".tmp." in p.name]
    # A fresh version path is created (positive control).
    es._write_version_exclusive(path.with_name("v9.json"), {"x": 1})
    assert json.loads(path.with_name("v9.json").read_text()) == {"x": 1}


def test_save_never_rewrites_an_existing_version(proj):
    es.save(proj, "hosts", ["h1"])
    v1 = _set_dir(proj, "hosts") / "v1.json"
    before, mtime = v1.read_bytes(), v1.stat().st_mtime_ns
    es.save(proj, "hosts", ["h1", "h2"])
    assert v1.read_bytes() == before and v1.stat().st_mtime_ns == mtime
    assert (_set_dir(proj, "hosts") / "v2.json").is_file()


def test_save_loses_race_and_takes_next_version(proj, monkeypatch):
    es.save(proj, "hosts", ["h1"])
    real = es._write_version_exclusive
    calls = []

    def racing(path, rec):
        if not calls:  # another writer creates v2 just before us
            calls.append(path.name)
            real(path, {**rec, "ids": ["other"], "sha256": "other"})
        return real(path, rec)
    monkeypatch.setattr(es, "_write_version_exclusive", racing)
    out = es.save(proj, "hosts", ["h1", "h2"])
    assert calls == ["v2.json"] and out["version"] == 3 and out["supersedes"] == 2
    assert es.get(proj, "hosts", 2)["ids"] == ["other"]
    assert es.get(proj, "hosts", 3)["ids"] == ["h1", "h2"]


# -- per-project isolation ----------------------------------------------------------

def test_sets_are_per_project(tmp_path, home):
    a, b = tmp_path / "a", tmp_path / "b"
    a.mkdir()
    b.mkdir()
    es.save(a, "hosts", ["a1"])
    assert [s["name"] for s in es.list_sets(a)] == ["hosts"]
    assert es.list_sets(b) == []
    with pytest.raises(es.EntitySetError, match="Unknown entity set"):
        es.get(b, "hosts")
    es.save(b, "hosts", ["b1", "b2"])
    assert es.get(a, "hosts")["ids"] == ["a1"] and es.get(b, "hosts")["ids"] == ["b1", "b2"]
    assert es.project_key(a) != es.project_key(b)
    # The key is of the realpath: a symlink to a project is the same project.
    link = tmp_path / "a_link"
    link.symlink_to(a)
    assert es.get(link, "hosts")["ids"] == ["a1"]
    assert (ds.store_root() / "entity_sets" / es.project_key(a) / "hosts" / "v1.json").is_file()


def test_resolve_ref(proj):
    es.save(proj, "hosts", ["h1"])
    es.save(proj, "hosts", ["h1", "h2"])
    ids, info = es.resolve_ref(proj, "@hosts")
    assert ids == ["h1", "h2"] and info["name"] == "hosts" and info["version"] == 2
    ids, info = es.resolve_ref(proj, "@hosts@v1")
    assert ids == ["h1"] and info["version"] == 1 and len(info["sha256"]) == 64
    assert es.resolve_ref(proj, "plain") == ("plain", {})
    assert es.resolve_ref(proj, 5) == (5, {})


# -- tools through the execution path ----------------------------------------------

def _tools():
    from app.mcp.enhanced_tools import DirectMCPTool
    from app.mcp.tools.dataset_tools import (
        AnalyzeTool, DatasetListTool, EntitySetGetTool, EntitySetSaveTool,
    )
    return [DirectMCPTool(t()) for t in
            (AnalyzeTool, DatasetListTool, EntitySetSaveTool, EntitySetGetTool)]


def _ctx(root, name, args):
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
        tool_id="tc-es", tool_name=name, actual_tool_name=name,
        args=dict(args), all_tools=_tools(),
        internal_tool_names=set(), mcp_manager=manager, project_root=str(root),
        conversation_id="conv-es", conversation=[], recent_commands=[],
        inter_tool_delay={'current': 0.0, 'min': 0.0, 'max': 1, 'decay_factor': 0.6,
                          'growth_factor': 2.5, 'last_was_throttled': False},
        iteration_start_time=0, track_yield_fn=lambda x: x,
        drain_feedback_fn=lambda: [], executor=executor,
    )


async def _model_text(root, name, args) -> str:
    from app.tool_execution import execute_single_tool
    events = []

    async def pull():
        async for ev in execute_single_tool(_ctx(root, name, args)):
            events.append(ev)
    await asyncio.wait_for(pull(), 60)
    model = [e for e in events if e.get("type") == "tool_result_for_model"]
    assert model, f"no tool_result_for_model event: {[e.get('type') for e in events]}"
    return json.dumps(model[-1])


@pytest.mark.asyncio
async def test_save_and_get_tools_through_execute(proj):
    text = await _model_text(proj, "entity_set_save",
                             {"name": "hosts", "ids": ["h2", "h1", 3], "kind": "host"})
    assert "@hosts@v1" in text
    assert es.get(proj, "hosts")["ids"] == ["3", "h1", "h2"]
    text = await _model_text(proj, "entity_set_get", {"name": "@hosts@v1"})
    assert "h1" in text and "h2" in text and "@hosts@v1" in text
    assert str(proj) not in text  # project_root is not echoed back
    text = await _model_text(proj, "entity_set_save", {"name": "Bad", "ids": ["x"]})
    assert "Invalid entity-set name" in text


@pytest.mark.asyncio
async def test_save_from_dataset_column(proj):
    pytest.importorskip("pandas")
    meta = ds.register_dataset(
        records=[{"host": "h1", "v": 1}, {"host": "h2", "v": 2},
                 {"host": "h1", "v": 3}, {"host": None, "v": 4}],
        project_root=str(proj), conversation_id="conv-es")
    text = await _model_text(proj, "entity_set_save",
                             {"name": "from_ds", "from_dataset": meta["id"], "column": "host"})
    assert "@from_ds@v1" in text and meta["id"] in text
    assert es.get(proj, "from_ds")["ids"] == ["h1", "h2"]
    # Integer column -> decimal ids.
    meta2 = ds.register_dataset(records=[{"k": 10}, {"k": 2}, {"k": 10}],
                                project_root=str(proj), conversation_id="conv-es")
    await _model_text(proj, "entity_set_save",
                      {"name": "ints", "from_dataset": meta2["id"], "column": "k"})
    assert es.get(proj, "ints")["ids"] == ["10", "2"]
    text = await _model_text(proj, "entity_set_save",
                             {"name": "nope", "from_dataset": meta["id"], "column": "missing"})
    assert "no column 'missing'" in text
    text = await _model_text(proj, "entity_set_save",
                             {"name": "both", "ids": ["a"], "from_dataset": meta["id"], "column": "host"})
    assert "exactly one of ids or from_dataset" in text
    text = await _model_text(proj, "entity_set_save", {"name": "nocol", "from_dataset": meta["id"]})
    assert "needs column" in text
    assert {s["name"] for s in es.list_sets(proj)} == {"from_ds", "ints"}


def _analyze_results():
    return [m for m in ds.list_datasets(conversation_id="conv-es")
            if (m.get("source") or {}).get("kind") == "analyze"]


@pytest.mark.asyncio
async def test_analyze_resolves_latest_and_records_pinned_lineage(proj):
    pytest.importorskip("duckdb")
    es.save(proj, "hosts", ["h1", "007"])
    v2 = es.save(proj, "hosts", ["h1", "h3", "007"])
    text = await _model_text(proj, "analyze", {
        "sql": "SELECT e.host, e.n FROM e JOIN s ON e.host = s.id ORDER BY e.host",
        "inputs": {"e": "events.csv", "s": "@hosts"},
    })
    (stored,) = _analyze_results()
    rows = ds.read_rows(stored["id"])["rows"]
    # 007 keeps its leading zeros: the set is read as VARCHAR (events.csv's host is too).
    assert [r["host"] for r in rows] == ["007", "h1", "h3"], rows
    assert stored["id"] in text
    inputs = ds.load_meta(stored["id"])["lineage"]["inputs"]
    entry = next(i for i in inputs if i["alias"] == "s")
    assert entry == {"alias": "s", "entity_set": "hosts", "version": 2,
                     "sha256": v2["sha256"], "ref": "@hosts@v2"}
    assert "id" not in entry  # no dataset id: the set is not a dataset
    # The file input keeps its usual entry (positive control for the other branch).
    assert next(i for i in inputs if i["alias"] == "e")["id"].startswith("ds_")


@pytest.mark.asyncio
async def test_analyze_pinned_version_uses_that_population(proj):
    pytest.importorskip("duckdb")
    v1 = es.save(proj, "hosts", ["h1"])
    es.save(proj, "hosts", ["h1", "h2", "h3"])
    await _model_text(proj, "analyze", {
        "sql": "SELECT count(*) AS n, min(typeof(id)) AS t FROM s",
        "inputs": {"s": "@hosts@v1"},
    })
    (stored,) = _analyze_results()
    assert ds.read_rows(stored["id"])["rows"] == [{"n": 1, "t": "VARCHAR"}]
    (entry,) = ds.load_meta(stored["id"])["lineage"]["inputs"]
    assert entry["ref"] == "@hosts@v1" and entry["version"] == 1 and entry["sha256"] == v1["sha256"]


@pytest.mark.asyncio
async def test_analyze_unknown_set_is_an_input_error(proj):
    pytest.importorskip("duckdb")
    text = await _model_text(proj, "analyze", {"sql": "SELECT * FROM s", "inputs": {"s": "@ghost"}})
    assert "Unknown entity set 'ghost'" in text
    text = await _model_text(proj, "analyze", {"sql": "SELECT * FROM s", "inputs": {"s": "@Bad@v1"}})
    assert "Invalid entity-set reference" in text
    es.save(proj, "hosts", ["h1"])
    text = await _model_text(proj, "analyze", {"sql": "SELECT * FROM s", "inputs": {"s": "@hosts@v7"}})
    assert "no version 7" in text
    assert _analyze_results() == []
    # The same call with an existing version is stored (positive control).
    await _model_text(proj, "analyze", {"sql": "SELECT * FROM s", "inputs": {"s": "@hosts@v1"}})
    assert len(_analyze_results()) == 1


@pytest.mark.asyncio
async def test_dataset_list_gains_entity_sets(proj):
    es.save(proj, "hosts", ["h1"])
    es.save(proj, "hosts", ["h1", "h2"])
    es.save(proj, "tenants", ["t1"], kind="tenant")
    meta = ds.register_dataset(records=[{"a": 1}], project_root=str(proj), conversation_id="conv-es")
    text = await _model_text(proj, "dataset_list", {})
    from app.mcp.tools import dataset_tools as dt
    from app.mcp.tools.dataset_tools import DatasetListTool
    if "name_contains" in dt.DatasetListInput.model_fields:
        # Slice A of design/dataset-reuse.md: sets moved to entity_set_list.
        out = await DatasetListTool().execute(_workspace_path=str(proj))
        assert "entity_sets" not in out
        listed = await dt.EntitySetListTool().execute(_workspace_path=str(proj))
        text = json.dumps(listed) + " entity_sets"
        out["entity_sets"] = listed["entity_sets"]
    else:
        out = await DatasetListTool().execute(_workspace_path=str(proj), all_conversations=True)
    assert [d["id"] for d in out["datasets"]] == [meta["id"]] and out["count"] == 1
    assert set(out["datasets"][0]) >= {"id", "name", "row_count", "columns", "vega_data"}
    sets = {s["name"]: s for s in out["entity_sets"]}
    assert set(sets) == {"hosts", "tenants"}
    assert sets["hosts"]["version"] == 2 and sets["hosts"]["versions"] == [1, 2]
    assert sets["hosts"]["ref"] == "@hosts@v2" and sets["tenants"]["kind"] == "tenant"
    assert "ids" not in sets["hosts"]
    assert "@hosts@v2" in text and "entity_sets" in text


# -- seam: registration, description, prompt ---------------------------------------

def test_tools_registered_and_named_in_category():
    from app.mcp.builtin_tools import BUILTIN_TOOL_CATEGORIES, get_dataset_tools
    from app.mcp.tools.dataset_tools import EntitySetGetTool, EntitySetSaveTool
    tools = get_dataset_tools()
    assert EntitySetSaveTool in tools and EntitySetGetTool in tools
    assert callable(EntitySetSaveTool().execute) and callable(EntitySetGetTool().execute)
    desc = BUILTIN_TOOL_CATEGORIES["datasets"]["description"]
    assert "entity_set_save" in desc and "entity_set_get" in desc and "analyze" in desc
    assert {"entity_set_save", "entity_set_get"} <= {t().name for t in tools}


def test_analyze_description_names_entity_set_inputs():
    from app.mcp.tools.dataset_tools import AnalyzeInput, AnalyzeTool
    assert "@name@vN" in AnalyzeTool().description
    assert "@name" in AnalyzeInput.model_fields["inputs"].description


def test_prompt_says_cite_as_name_at_version(monkeypatch):
    monkeypatch.setattr("app.mcp.builtin_tools.is_builtin_category_enabled",
                        lambda name: name == "datasets")
    from app.utils.session_context_prompt import _format_data_section
    text = "\n".join(_format_data_section())
    assert "entity_set_save" in text and "@name@vN" in text and "'@name'" in text
    assert "analyze(" in text
    # Slice-2 tools are not named to the model.
    for absent in ("dataset_pull", "dataset_find", "dataset_missing"):
        assert absent not in text
