"""Parquet inputs through both public dataset tools, not just the SQL engine."""
import pytest

pd = pytest.importorskip("pandas")
pytest.importorskip("pyarrow")
pytest.importorskip("duckdb")
pytest.importorskip("sqlglot")

from app.mcp.tools import dataset_tools as tools
from app.utils import dataset_store as ds


@pytest.fixture
def project(tmp_path, monkeypatch):
    monkeypatch.setenv("ZIYA_HOME", str(tmp_path / "home"))
    # Keep this test's readable boundary independent of workstation settings.
    monkeypatch.setattr(tools, "_get_all_readable_prefixes", lambda: [])
    root = tmp_path / "project"
    root.mkdir()
    frame = pd.DataFrame({"device": ["a", "a", "b"], "value": [1, 2, 5]})
    frame.to_csv(root / "input.csv", index=False)
    frame.to_parquet(root / "input.parquet", index=False)
    return root


async def call(root, route, path):
    if route == "register":
        return await tools.DatasetRegisterTool().execute(
            path=path, _workspace_path=str(root),
        )
    return await tools.AnalyzeTool().execute(
        sql="SELECT device, sum(value) AS total FROM t GROUP BY device ORDER BY device",
        inputs={"t": path}, _workspace_path=str(root),
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("route", ["register", "analyze"])
@pytest.mark.parametrize("suffix", ["csv", "parquet"])
async def test_tabular_file_reaches_the_public_tool(project, route, suffix):
    result = await call(project, route, f"input.{suffix}")
    assert not result.get("error"), result
    assert result["vega_data"]["url"] == f"ziya://dataset/{result['id']}"
    rows = ds.read_rows(result["id"])["rows"]
    if route == "register":
        assert rows == [
            {"device": "a", "value": 1}, {"device": "a", "value": 2},
            {"device": "b", "value": 5},
        ]
        assert ds.load_meta(result["id"])["source"]["path"].endswith(f"input.{suffix}")
    else:
        assert rows == [{"device": "a", "total": 3}, {"device": "b", "total": 5}]
        (source,) = result["lineage"]["inputs"]
        assert source["alias"] == "t"
        assert source["path"].endswith(f"input.{suffix}")
        assert source["sha256"] == ds.load_meta(source["id"])["sha256"]


@pytest.mark.asyncio
@pytest.mark.parametrize("route", ["register", "analyze"])
async def test_parquet_does_not_bypass_path_validation(project, route):
    outside = project.parent / "outside.parquet"
    pd.DataFrame({"value": [1]}).to_parquet(outside, index=False)
    result = await call(project, route, str(outside))
    assert result.get("error") and "outside the allowed directories" in result["message"]
    assert ds.list_datasets() == []


@pytest.mark.asyncio
@pytest.mark.parametrize("route", ["register", "analyze"])
async def test_bad_parquet_is_reported_as_a_parse_error(project, route):
    (project / "bad.parquet").write_text("not a parquet file")
    result = await call(project, route, "bad.parquet")
    assert result.get("error") and "Could not parse bad.parquet" in result["message"]
    assert ds.list_datasets() == []


@pytest.mark.asyncio
@pytest.mark.parametrize("route", ["register", "analyze"])
async def test_parquet_keeps_the_ingestion_limit(project, monkeypatch, route):
    """The row limit is a copy's.  A Parquet file is read in place, as a
    by-reference dataset, by both routes (design/dataset-reuse.md §4, §13),
    so a file over the limit is registered and analysed, not refused."""
    monkeypatch.setattr(ds, "MAX_INGEST_ROWS", 2)
    result = await call(project, route, "input.parquet")
    assert not result.get("error"), result
    if route == "register":
        assert result["storage"] == "ref" and result["row_count"] == 3
        assert not (ds.store_root() / result["id"] / "data.parquet").exists()
        return
    assert ds.read_rows(result["id"])["rows"] == [{"device": "a", "total": 3},
                                                  {"device": "b", "total": 5}]
    (source,) = result["lineage"]["inputs"]
    ref = ds.load_meta(source["id"])
    assert source["storage"] == "ref" and ref["storage"] == "ref" and ref["row_count"] == 3
    assert ref["file"]["path"] == str((project / "input.parquet").resolve())
    assert not (ds.store_root() / source["id"] / "data.parquet").exists()   # nothing copied
