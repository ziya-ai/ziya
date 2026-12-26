"""
The seam from a capability metadata provider's ``requirements()`` to the
Bench's ``missing`` rows: registered provider -> app.plugins
.capability_requirements -> app.services.bench.missing_capabilities.
"""
from __future__ import annotations

import sys

import pytest

import app.mcp.manager as mcp_manager
import app.plugins as plugins
from app.services import bench as svc


class _Manager:
    server_configs = {"have-it": {}, "renamed": {"service_id": "by-service-id"}}


class _Provider:
    provider_id = "test"

    def __init__(self, rows):
        self._rows = rows

    def describe(self, kind, name, path=None, config=None):
        return {"groups": [], "default": None}

    def requirements(self):
        return self._rows


@pytest.fixture
def missing(monkeypatch):
    def run(rows):
        monkeypatch.setattr(plugins, "_capability_metadata_providers", [_Provider(rows)])
        monkeypatch.setattr(mcp_manager, "get_mcp_manager", lambda: _Manager())
        return {r["name"]: r for r in svc.missing_capabilities()}
    return run


def row(name, **over):
    return {"kind": "mcp", "name": name, "group": ["Pkg"], "installable": False, **over}


def test_configured_servers_are_subtracted_and_the_rest_listed(missing):
    out = missing([row("have-it"), row("by-service-id"), row("absent")])
    assert set(out) == {"absent"}
    assert out["absent"]["groups"] == [["Pkg"]]


def test_a_plain_row_has_no_note_config_or_blockers(missing):
    r = missing([row("absent")])["absent"]
    assert (r["note"], r["config"], r["blockers"]) == (None, None, [])


def test_the_provider_note_reaches_the_row(missing):
    assert missing([row("absent", note="  run pkg-setup first ")])["absent"]["note"] == "run pkg-setup first"


def test_a_config_that_names_a_missing_path_is_reported(missing, tmp_path):
    gone = tmp_path / "upstream"
    r = missing([row("absent", config={"command": sys.executable, "args": ["launch.py"],
                                       "env": {"SRC": str(gone)}, "timeout": 5})])["absent"]
    assert r["config"] == {"command": sys.executable, "args": ["launch.py"], "env": {"SRC": str(gone)}}
    assert r["blockers"] == [f"{gone} does not exist"]


def test_a_config_with_nothing_missing_has_no_blockers(missing):
    r = missing([row("absent", config={"command": sys.executable})])["absent"]
    assert r["config"]["command"] == sys.executable
    assert r["blockers"] == []


def test_a_config_without_a_command_is_dropped(missing):
    r = missing([row("absent", config={"args": ["x"]})])["absent"]
    assert r["config"] is None and r["blockers"] == []


def test_two_packages_wanting_one_server_give_one_row_with_the_first_config(missing):
    out = missing([row("absent", group=["A"]),
                   row("absent", group=["B"], note="from B", config={"command": sys.executable})])
    assert list(out) == ["absent"]
    r = out["absent"]
    assert r["groups"] == [["A"], ["B"]]
    assert r["note"] == "from B" and r["config"]["command"] == sys.executable
