"""JSON table selection reaches storage through the advertised tool schema."""
import json

import pytest

from app.mcp.tools.dataset_tools import DatasetRegisterTool
from app.utils import dataset_store as ds


@pytest.fixture
def project(tmp_path, monkeypatch):
    monkeypatch.setenv("ZIYA_HOME", str(tmp_path / "home"))
    root = tmp_path / "project"
    root.mkdir()
    (root / "tables.json").write_text(json.dumps({
        "first": [{"value": 1}],
        "second": [{"value": 9}],
        "run": {"items": [{"value": 17}]},
    }))
    return root


def test_tool_schema_exposes_json_table_selection():
    schema = DatasetRegisterTool.InputSchema.model_json_schema()
    assert "record_path" in schema["properties"]
    assert "record_path" not in schema.get("required", [])


@pytest.mark.asyncio
@pytest.mark.parametrize("member,value", [("second", 9), ("run.items", 17)])
async def test_selected_rows_and_provenance_reach_the_tool(project, member, value):
    # Validate through the advertised schema: an undeclared field would be
    # discarded here, even if execute() happened to accept arbitrary kwargs.
    args = DatasetRegisterTool.InputSchema(
        path="tables.json", record_path=member,
    ).model_dump(exclude_none=True)
    result = await DatasetRegisterTool().execute(
        **args, _workspace_path=str(project),
    )
    assert not result.get("error"), result
    assert ds.read_rows(result["id"])["rows"] == [{"value": value}]
    assert result["source"]["record_path"] == member
    assert ds.load_meta(result["id"])["source"]["record_path"] == member
    assert result["name"] == f"tables.json#{member}"


@pytest.mark.asyncio
@pytest.mark.parametrize("member,diagnostic", [
    (None, "several array-of-objects members"),
    ("run.absent", "not found"),
])
async def test_ambiguous_or_missing_member_is_not_silently_selected(project, member, diagnostic):
    result = await DatasetRegisterTool().execute(
        path="tables.json", record_path=member, _workspace_path=str(project),
    )
    assert result.get("error") and diagnostic in result["message"]
    assert ds.list_datasets() == []


@pytest.mark.asyncio
async def test_single_table_still_selects_automatically(project):
    (project / "single.json").write_text('{"items": [{"value": 3}], "schema": 1}')
    result = await DatasetRegisterTool().execute(
        path="single.json", _workspace_path=str(project),
    )
    assert not result.get("error"), result
    assert ds.read_rows(result["id"])["rows"] == [{"value": 3}]
