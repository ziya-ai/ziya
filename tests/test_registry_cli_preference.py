"""
The engine names no registry command-line tool: providers declare their own.

Some registries install their servers through a command-line tool of their
own.  Three places ask whether that tool is present: the prerequisite check
for such an install, GET /api/mcp/registry/check-binary, and the
mcp_registry_installed flag of /api/info.  Each used to carry a tool name.
They now share InstallationHelper.find_registry_cli, which looks for what the
registered providers declare (RegistryProvider.cli_executables), so with no
such provider loaded nothing is looked for and nothing is reported.

The /api/info flag is a one-line call of that helper inside a handler that
also probes cloud credentials; it is not exercised here.
"""
from types import SimpleNamespace

import pytest

import app.plugins as plugins
from app.mcp.registry.installation_helper import InstallationHelper
from app.mcp.registry.interface import InstallationType
from app.routes.mcp_registry_routes import check_mcp_registry_binary

NEW, OLD = "acme-registry", "acme-registry-legacy"
NONE = {"available": False, "path": None, "binary": None}


@pytest.fixture
def providers(monkeypatch):
    """The plugin registry's provider list, emptied for the test."""
    registered = []
    monkeypatch.setattr(plugins, "_registry_providers", registered)
    return registered


@pytest.fixture
def on_path(monkeypatch):
    present = set()
    monkeypatch.setattr(
        "shutil.which", lambda name, *a, **k: f"/opt/bin/{name}" if name in present else None)
    return present


def _declares(*names):
    return SimpleNamespace(cli_executables=names)


def test_a_provider_declares_no_tool_by_default():
    from app.mcp.registry.providers.github import GitHubRegistryProvider
    assert GitHubRegistryProvider().cli_executables == ()


def test_nothing_is_looked_for_when_no_provider_declares_a_tool(providers, on_path):
    providers.append(SimpleNamespace())          # a provider without the attribute
    providers.append(_declares())
    on_path.update({NEW, OLD})                   # present, but nobody asked for them

    assert InstallationHelper.registry_cli_executables() == ()
    assert InstallationHelper.find_registry_cli() is None
    assert check_mcp_registry_binary() == NONE
    ok, message = InstallationHelper.check_prerequisites(InstallationType.MCP_REGISTRY)
    assert ok is False
    assert "No registry provider" in message


def test_declared_tools_keep_provider_order_without_duplicates(providers):
    providers.extend([_declares(NEW, OLD), _declares("other-cli", NEW)])
    assert InstallationHelper.registry_cli_executables() == (NEW, OLD, "other-cli")


@pytest.mark.parametrize("installed, expected", [
    ({NEW, OLD}, (NEW, f"/opt/bin/{NEW}")),
    ({NEW}, (NEW, f"/opt/bin/{NEW}")),
    ({OLD}, (OLD, f"/opt/bin/{OLD}")),
    (set(), None),
])
def test_the_first_declared_tool_on_path_is_the_one_found(providers, on_path, installed, expected):
    providers.append(_declares(NEW, OLD))
    on_path.update(installed)

    assert InstallationHelper.find_registry_cli() == expected
    assert check_mcp_registry_binary() == (
        {"available": True, "path": expected[1], "binary": expected[0]} if expected else NONE)
    assert InstallationHelper.check_prerequisites(InstallationType.MCP_REGISTRY)[0] is bool(expected)


def test_a_missing_tool_is_named_by_the_preferred_one(providers, on_path):
    providers.append(_declares(NEW, OLD))
    ok, message = InstallationHelper.check_prerequisites(InstallationType.MCP_REGISTRY)
    assert ok is False
    assert message.startswith(f"{NEW} is not installed")
    assert OLD not in message


def test_other_prerequisites_are_unchanged(providers, on_path):
    assert InstallationHelper.check_prerequisites(InstallationType.NPM)[0] is False
    on_path.add("npm")
    assert InstallationHelper.check_prerequisites(InstallationType.NPM) == (True, "")


def test_the_install_type_round_trips_through_its_wire_value():
    assert InstallationType.MCP_REGISTRY.value == "registry-cli"
    for spelling in ("registry-cli", "registry"):
        assert InstallationHelper.detect_installation_type(
            {"type": spelling}) is InstallationType.MCP_REGISTRY
