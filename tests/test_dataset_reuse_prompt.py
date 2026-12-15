"""The "Working with data" prompt lines of design/dataset-reuse.md §12.

They name ``dataset_search``, ``dataset_append`` and the script client, so
each named piece must exist: a line that names a tool that is not
registered sends the model to it.  Asserted across the seam: the names in
the prompt against the tools the registry serves and the module a script
imports.
"""
import importlib.util

import pytest

from app.utils import session_context_prompt as scp


def _section(monkeypatch):
    monkeypatch.setattr("app.mcp.builtin_tools.is_builtin_category_enabled", lambda n: True)
    return "\n".join(scp._format_data_section())


def test_the_section_sends_job_outputs_and_files_to_the_right_route(monkeypatch):
    text = _section(monkeypatch)
    assert "Files a job declares in `outputs` become datasets" in text
    assert "Register a file with" not in text                    # the line that misrouted models
    assert "`dataset_register`" in text                          # workbooks, inline rows
    assert "The first call of any request that needs rows from a source is `dataset_search`" in text
    assert "one of three routes, never two" in text
    assert "from ziya_dataset_client import ziya_datasets" in text


def test_every_tool_the_section_names_is_registered(monkeypatch):
    from app.mcp.builtin_tools import get_builtin_tools_for_category
    text = _section(monkeypatch)
    served = {t().name for t in get_builtin_tools_for_category("datasets")}
    for name in ("dataset_search", "dataset_append", "dataset_register", "analyze",
                 "entity_set_save"):
        assert f"`{name}" in text, name
        assert name in served, name


def test_the_client_the_section_names_is_importable_from_the_path_jobs_get():
    from app.utils.dataset_api import client_dir
    spec = importlib.util.spec_from_file_location(
        "ziya_dataset_client", f"{client_dir()}/ziya_dataset_client.py")
    assert spec is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    assert callable(mod.ziya_datasets)


def test_the_section_is_empty_when_the_category_is_off(monkeypatch):
    monkeypatch.setattr("app.mcp.builtin_tools.is_builtin_category_enabled",
                        lambda n: n != "datasets")
    assert scp._format_data_section() == []
    monkeypatch.setattr("app.mcp.builtin_tools.is_builtin_category_enabled", lambda n: True)
    assert scp._format_data_section()                            # positive control
