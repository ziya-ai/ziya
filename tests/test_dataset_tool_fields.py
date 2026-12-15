"""The model-facing dataset tools after design/dataset-reuse.md §12 (tool diff of 2026-12-12).

dataset_register describes a file read in place (label, time_col,
entity_col, covers) or makes a keyed dataset (key); dataset_describe and
dataset_preview take a keyed dataset's name, and describe answers what of a
window is covered; entity_set_save(from_dataset=) reads distinct values with
DuckDB.  Driven through ``execute`` as the executor calls it.  Skipped until
the tool diff is applied (keyed on the field it adds).
"""
import asyncio

import pytest

pytest.importorskip("duckdb")
pytest.importorskip("sqlglot")

from app.mcp.tools import dataset_tools as T  # noqa: E402

APPLIED = "covers" in T.DatasetRegisterInput.model_fields
pytestmark = pytest.mark.skipif(not APPLIED, reason="dataset_tools diff not applied")


def run(coro):
    return asyncio.new_event_loop().run_until_complete(coro)


@pytest.fixture
def root(tmp_path, monkeypatch):
    monkeypatch.setenv("ZIYA_HOME", str(tmp_path / "home"))
    monkeypatch.setattr(T, "_get_all_readable_prefixes", lambda: [])
    from app.utils import dataset_catalog
    dataset_catalog._reset_for_tests()
    r = tmp_path / "proj"
    r.mkdir()
    yield r
    dataset_catalog._reset_for_tests()


def _csv(root, name="day.csv"):
    (root / name).write_text("entity,ts,v\ne1,2026-01-01T00:00:00Z,1\ne2,2026-01-01T01:00:00Z,2\n")
    return name


def test_register_a_file_with_its_covers_then_describe_says_what_is_missing(root):
    name = _csv(root)
    reg = run(T.DatasetRegisterTool().execute(
        path=name, label="t.minute loss", time_col="ts", entity_col="entity",
        covers={"t0": "2026-01-01", "t1": "2026-01-02", "entities": ["e1", "e2", "e9"]},
        _workspace_path=str(root)))
    assert not reg.get("error"), reg
    assert reg["storage"] == "ref" and reg["label"] == "t.minute loss" and reg["covers"]
    d = run(T.DatasetDescribeTool().execute(
        id=reg["id"], t0="2026-01-01", t1="2026-01-03", entities=["e1", "e9"],
        _workspace_path=str(root)))
    ans = d["coverage_answer"]
    assert ans["covered"] == [{"entities": ["e1", "e9"],
                               "windows": [["2026-01-01T00:00:00Z", "2026-01-02T00:00:00Z"]]}]
    assert ans["missing"] == [{"entities": ["e1", "e9"],
                               "windows": [["2026-01-02T00:00:00Z", "2026-01-03T00:00:00Z"]]}]


def test_registering_the_same_path_again_replaces_its_covers(root):
    name = _csv(root)
    first = run(T.DatasetRegisterTool().execute(
        path=name, time_col="ts", covers={"t0": "2026-01-01", "t1": "2026-01-02"},
        _workspace_path=str(root)))
    again = run(T.DatasetRegisterTool().execute(
        path=name, time_col="ts", covers={"t0": "2026-02-01", "t1": "2026-02-02"},
        _workspace_path=str(root)))
    assert again["id"] == first["id"]
    assert [c["t0"] for c in again["covers"]] == ["2026-02-01T00:00:00Z"]


def test_covers_on_a_copy_are_refused_with_the_reason(root):
    out = run(T.DatasetRegisterTool().execute(
        records=[{"a": 1}], covers={"t0": "2026-01-01", "t1": "2026-01-02"},
        _workspace_path=str(root)))
    assert out.get("error") and "file read in place" in out["message"]


def test_register_with_key_makes_a_keyed_dataset_found_by_name(root):
    name = _csv(root)
    reg = run(T.DatasetRegisterTool().execute(
        path=name, name="t_minute", key=["entity", "ts"], time_col="ts", entity_col="entity",
        covers={"t0": "2026-01-01", "t1": "2026-01-02", "entities": ["e1", "e2"]},
        _workspace_path=str(root)))
    assert not reg.get("error"), reg
    assert reg["name"] == "t_minute" and reg["created"] is True and reg["rows_added"] == 2
    d = run(T.DatasetDescribeTool().execute(id="t_minute", _workspace_path=str(root)))
    assert d["id"] == reg["id"] and d["storage"] == "keyed" and d["key"] == ["entity", "ts"]
    p = run(T.DatasetPreviewTool().execute(id="t_minute", limit=5, _workspace_path=str(root)))
    assert p["returned"] == 2
    missing = run(T.DatasetDescribeTool().execute(
        id="t_minute", t0="2026-01-01", t1="2026-01-02", entities=["e1", "e3"],
        _workspace_path=str(root)))["coverage_answer"]["missing"]
    assert missing == [{"entities": ["e3"],
                        "windows": [["2026-01-01T00:00:00Z", "2026-01-02T00:00:00Z"]]}]


def test_register_with_key_needs_a_name(root):
    out = run(T.DatasetRegisterTool().execute(path=_csv(root), key=["entity"],
                                              _workspace_path=str(root)))
    assert out.get("error") and "needs name" in out["message"]


def test_an_unknown_argument_is_refused_not_ignored(root):
    out = run(T.DatasetRegisterTool().execute(path=_csv(root), meta={"label": "x"},
                                              _workspace_path=str(root)))
    assert out.get("error") and "does not take meta" in out["message"]
    out = run(T.DatasetDescribeTool().execute(id="ds_0000000000000000", window="x",
                                              _workspace_path=str(root)))
    assert out.get("error") and "does not take window" in out["message"]


def test_describe_of_an_unknown_name_says_how_to_find_one(root):
    out = run(T.DatasetDescribeTool().execute(id="orders", _workspace_path=str(root)))
    assert out.get("error") and "dataset_search" in out["message"]


def test_entity_set_from_a_file_read_in_place_takes_every_distinct_value(root, monkeypatch):
    from app.utils import dataset_store as ds
    (root / "hosts.csv").write_text("host\n" + "".join(f"h{i % 9}\n" for i in range(20000)))
    reg = run(T.DatasetRegisterTool().execute(path="hosts.csv", _workspace_path=str(root)))
    # Above the copy row limit: a pandas load would be cut there.
    monkeypatch.setattr(ds, "MAX_INGEST_ROWS", 10)
    out = run(T.EntitySetSaveTool().execute(name="hosts", from_dataset=reg["id"], column="host",
                                            _workspace_path=str(root)))
    assert not out.get("error"), out
    got = run(T.EntitySetGetTool().execute(name="hosts", _workspace_path=str(root)))
    assert sorted(got["ids"]) == [f"h{i}" for i in range(9)]
