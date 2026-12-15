"""Explicit file formats connect job outputs to registration and analysis."""
import pytest

from app.mcp.tools import dataset_tools as tools
from app.utils import dataset_store as ds


@pytest.fixture
def project(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("ZIYA_HOME", str(tmp_path / "home"))
    monkeypatch.setattr(tools, "_get_all_readable_prefixes", lambda: [])
    root = tmp_path / "project"
    root.mkdir()
    return root


@pytest.mark.asyncio
@pytest.mark.parametrize("filename", ["result.out", "result"])
@pytest.mark.parametrize("format,body", [
    ("csv", "name,value\na,3\nb,4\n"),
    ("tsv", "name\tvalue\na\t3\nb\t4\n"),
    ("json", '[{"name":"a","value":3},{"name":"b","value":4}]'),
    ("jsonl", '{"name":"a","value":3}\n{"name":"b","value":4}\n'),
    ("parquet", None),
])
async def test_explicit_format_reaches_analysis(project, filename, format, body):
    pytest.importorskip("duckdb")
    pytest.importorskip("sqlglot")
    path = project / filename
    if format == "parquet":
        pd = pytest.importorskip("pandas")
        pytest.importorskip("pyarrow")
        pd.DataFrame({"name": ["a", "b"], "value": [3, 4]}).to_parquet(path, index=False)
    else:
        path.write_text(body)
    args = tools.DatasetRegisterInput(path=filename, format=format).model_dump(exclude_none=True)
    assert args["format"] == format
    registered = await tools.DatasetRegisterTool().execute(**args, _workspace_path=str(project))
    assert not registered.get("error"), registered
    assert registered["source"]["format"] == format
    assert ds.load_meta(registered["id"])["source"]["format"] == format
    result = await tools.AnalyzeTool().execute(
        sql="SELECT sum(value) AS total FROM t",
        inputs={"t": registered["id"]}, _workspace_path=str(project),
    )
    assert not result.get("error"), result
    assert result["rows"] == [{"total": 7}]


@pytest.mark.asyncio
async def test_json_override_keeps_member_selection(project):
    (project / "result.out").write_text('{"run":{"items":[{"value":9}]}}')
    result = await tools.DatasetRegisterTool().execute(
        path="result.out", format="json", record_path="run.items",
        _workspace_path=str(project),
    )
    assert not result.get("error"), result
    assert ds.read_rows(result["id"])["rows"] == [{"value": 9}]
    assert result["source"]["record_path"] == "run.items"


@pytest.mark.asyncio
@pytest.mark.parametrize("mode,diagnostic", [
    ("omitted", "Unsupported dataset file type"),
    ("invalid", "Unsupported explicit dataset format"),
    ("inline", "format requires a file path"),
    ("malformed", "Could not parse"),
    ("outside", "outside the allowed directories"),
])
async def test_override_keeps_validation(project, monkeypatch, mode, diagnostic):
    (project / "result.out").write_text("name,value\na,3\nb,4\n")
    args = {"path": "result.out", "format": "csv"}
    if mode == "omitted":
        args.pop("format")
    elif mode == "invalid":
        args["format"] = "pickle"
    elif mode == "inline":
        args = {"records": [{"value": 3}], "format": "csv"}
    elif mode == "malformed":
        args["format"] = "json"
    elif mode == "outside":
        args["path"] = str(project.parent / "outside.out")
    result = await tools.DatasetRegisterTool().execute(**args, _workspace_path=str(project))
    assert result.get("error") and diagnostic in result["message"], result
    assert ds.list_datasets() == []


@pytest.mark.asyncio
async def test_an_explicit_format_file_over_the_row_limit_is_read_in_place(project, monkeypatch):
    """The row limit is a copy's; a file DuckDB reads is not copied."""
    pytest.importorskip("duckdb")
    (project / "result.out").write_text("name,value\na,3\nb,4\n")
    monkeypatch.setattr(ds, "MAX_INGEST_ROWS", 1)
    result = await tools.DatasetRegisterTool().execute(
        path="result.out", format="csv", _workspace_path=str(project))
    assert not result.get("error"), result
    assert result["row_count"] == 2 and result["storage"] == "ref"
    assert result["source"]["format"] == "csv"


@pytest.mark.asyncio
async def test_analyze_refusal_of_an_unlisted_extension_names_the_way_through(project):
    """``analyze`` has no format argument, so its refusal of ``result.out``
    must not say "pass format": it names dataset_register, and that route
    reads the same file."""
    pytest.importorskip("duckdb")
    pytest.importorskip("sqlglot")
    (project / "result.out").write_text("name,value\na,3\nb,4\n")
    sql = "SELECT sum(value) AS total FROM t"
    refused = await tools.AnalyzeTool().execute(
        sql=sql, inputs={"t": "result.out"}, _workspace_path=str(project))
    assert refused.get("error"), refused
    # The refusal names the exact call: the file's own path and the format
    # its first lines show (test_analyze_failure_messages.py covers the rest).
    assert "dataset_register(path='" in refused["message"]
    assert "result.out', format='csv')" in refused["message"]
    assert "pass format explicitly" not in refused["message"]
    registered = await tools.DatasetRegisterTool().execute(
        path="result.out", format="csv", _workspace_path=str(project))
    result = await tools.AnalyzeTool().execute(
        sql=sql, inputs={"t": registered["id"]}, _workspace_path=str(project))
    assert result["rows"] == [{"total": 7}]
