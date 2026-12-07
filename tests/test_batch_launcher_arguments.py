"""
Arguments bound for a Windows batch launcher are checked before the spawn.

On Windows ``npx`` and ``npm`` are ``.cmd`` files. Windows runs those through
cmd.exe, which parses their arguments as part of a command line, and
subprocess does not quote for it: ``npm install pkg&calc`` runs ``calc``.
The shell tool already refused such arguments. These paths did not:

  1. Starting an MCP server (``MCPClient.connect``), where the arguments are
     the persisted ``args`` of the server's config.
  2. ``npm install <package>`` for a registry package, issued from
     ``InstallationHelper.install_npm_package`` and from the GitHub and
     open-mcp providers. ``validate_package_identifier`` accepts ``pkg&calc``.

Asserted on what reaches the subprocess call and on what the caller is told.
Windows is simulated by ``sys.platform``; nothing here runs a batch file.
"""
import asyncio
import sys
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest

from app.mcp.client import MCPClient
from app.mcp.registry.installation_helper import InstallationHelper
from app.mcp.registry.interface import RegistryServiceInfo, ServiceStatus, SupportLevel
from app.utils.process_utils import BatchArgumentError, spawn_command

UNSAFE = ["a&whoami", "a|b", 'a"b', "%PATH%", "a<b", "a>b", "a^b", "a\nb"]
POISONED_PACKAGE = "demo-mcp&calc"


@pytest.fixture
def shims(tmp_path, monkeypatch):
    """A PATH whose npm and npx are batch files and whose node is an .exe."""
    bin_dir = tmp_path / "nodejs"
    bin_dir.mkdir()
    for name in ("npm.CMD", "npx.CMD", "node.EXE"):
        (bin_dir / name).write_text("")
    monkeypatch.setenv("PATH", str(bin_dir))
    monkeypatch.setenv("PATHEXT", ".EXE;.CMD")
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: home))
    return SimpleNamespace(
        npm=str(bin_dir / "npm.CMD"), npx=str(bin_dir / "npx.CMD"),
        node=str(bin_dir / "node.EXE"), home=home)


@pytest.fixture
def windows(monkeypatch, shims):
    monkeypatch.setattr(sys, "platform", "win32")
    return shims


@pytest.fixture
def posix(monkeypatch, shims):
    monkeypatch.setattr(sys, "platform", "linux")
    return shims


# ---------------------------------------------------------------------------
# spawn_command
# ---------------------------------------------------------------------------

def test_plain_arguments_reach_the_resolved_batch_file(windows):
    assert spawn_command(["npx", "-y", "server", "a b", "C:\\Users\\me\\data"]) == [
        windows.npx, "-y", "server", "a b", "C:\\Users\\me\\data"]


@pytest.mark.parametrize("arg", UNSAFE)
def test_batch_file_refuses_what_cmd_would_reinterpret(windows, arg):
    with pytest.raises(BatchArgumentError) as refused:
        spawn_command(["npx", "-y", arg])
    assert isinstance(refused.value, ValueError)
    assert "argument 2" in str(refused.value)
    assert arg not in str(refused.value)  # the value may be a secret


def test_batch_file_named_by_path_is_checked_too(windows):
    with pytest.raises(BatchArgumentError):
        spawn_command([windows.npx, "a&b"])


def test_an_exe_takes_the_same_arguments(windows):
    assert spawn_command(["node", "server.js", "a&b"]) == [windows.node, "server.js", "a&b"]


def test_nothing_is_refused_off_windows(posix):
    assert spawn_command(["npx", "a&b"]) == ["npx", "a&b"]


# ---------------------------------------------------------------------------
# 1. Starting an MCP server
# ---------------------------------------------------------------------------

def _connect(command, args):
    client = MCPClient({"name": "srv", "command": command, "args": args})
    spawn = AsyncMock(side_effect=OSError("not launched in this test"))
    with patch("asyncio.create_subprocess_exec", new=spawn):
        connected = asyncio.run(client.connect())
    return client, spawn, connected


def test_server_with_an_unsafe_argument_is_not_started(windows):
    client, spawn, connected = _connect(
        "npx", ["-y", "mcp-remote", "https://example.com/mcp?a=1&b=2"])

    spawn.assert_not_called()
    assert connected is False
    assert client.startup_failure["code"] == "batch_argument_unsafe"
    assert "npx" in client.startup_failure["summary"]
    assert "argument 3" in client.startup_failure["detail"]
    assert any(line.startswith("ERROR: Unsafe argument") for line in client.logs)


def test_server_with_plain_arguments_is_started_through_the_shim(windows):
    client, spawn, _ = _connect("npx", ["-y", "mcp-remote", "https://example.com/mcp"])

    assert list(spawn.call_args.args) == [
        windows.npx, "-y", "mcp-remote", "https://example.com/mcp"]
    assert (client.startup_failure or {}).get("code") != "batch_argument_unsafe"


def test_server_started_by_an_exe_keeps_its_argument(windows):
    _, spawn, _ = _connect("node", ["server.js", "--url=https://example.com/?a=1&b=2"])

    assert list(spawn.call_args.args) == [
        windows.node, "server.js", "--url=https://example.com/?a=1&b=2"]


def test_server_start_is_unchanged_off_windows(posix):
    _, spawn, _ = _connect("npx", ["-y", "mcp-remote", "https://example.com/mcp?a=1&b=2"])

    assert list(spawn.call_args.args) == [
        "npx", "-y", "mcp-remote", "https://example.com/mcp?a=1&b=2"]


# ---------------------------------------------------------------------------
# 2. npm install of a registry package
# ---------------------------------------------------------------------------

def _completed(*args, **kwargs):
    return SimpleNamespace(returncode=0, stdout="", stderr="")


def _service(**overrides):
    kwargs = dict(
        service_id="acme-tool", service_name="acme-tool",
        service_description="test fixture", version=1,
        status=ServiceStatus.ACTIVE, support_level=SupportLevel.COMMUNITY,
        created_at=datetime(2026, 1, 1), last_updated_at=datetime(2026, 1, 1),
        installation_instructions={}, provider_metadata={},
    )
    kwargs.update(overrides)
    return RegistryServiceInfo(**kwargs)


def _install(provider, service):
    async def detail(service_id):
        return service

    provider.get_service_detail = detail
    with patch("subprocess.run", side_effect=_completed) as run:
        result = asyncio.run(provider.install_service(service.service_id, ""))
    return result, [list(call.args[0]) for call in run.call_args_list]


def test_helper_refuses_a_package_cmd_would_split(windows, tmp_path):
    with patch("subprocess.run", side_effect=_completed) as run:
        result = InstallationHelper.install_npm_package(POISONED_PACKAGE, tmp_path)

    run.assert_not_called()
    assert result["success"] is False
    assert "batch file" in result["error"]


def test_helper_installs_a_plain_package_through_the_shim(windows, tmp_path):
    with patch("subprocess.run", side_effect=_completed) as run:
        result = InstallationHelper.install_npm_package("demo-mcp", tmp_path)

    assert run.call_args.args[0] == [windows.npm, "install", "demo-mcp"]
    assert result["success"] is True


def _github_service(package):
    return _service(installation_instructions={"command": ["npx", "-y", "demo-mcp"]},
                    provider_metadata={"npm_package": package}, repository_url=None)


def test_github_provider_refuses_a_package_cmd_would_split(windows):
    from app.mcp.registry.providers.github import GitHubRegistryProvider

    result, ran = _install(GitHubRegistryProvider(), _github_service(POISONED_PACKAGE))

    assert ran == []
    assert result.success is False
    assert "batch file" in result.error_message


def test_github_provider_installs_a_plain_package(windows):
    from app.mcp.registry.providers.github import GitHubRegistryProvider

    result, ran = _install(GitHubRegistryProvider(), _github_service("demo-mcp"))

    assert ran == [[windows.npm, "install", "demo-mcp"]]
    assert result.success is True, result.error_message


def test_github_provider_passes_the_same_package_off_windows(posix):
    """The identifier check accepts it, so the refusal above is the batch guard."""
    from app.mcp.registry.providers.github import GitHubRegistryProvider

    result, ran = _install(GitHubRegistryProvider(), _github_service(POISONED_PACKAGE))

    assert ran == [["npm", "install", POISONED_PACKAGE]]
    assert result.success is True, result.error_message


def _open_mcp_service(package):
    return _service(provider_metadata={"package": {"type": "npm", "name": package}})


def test_open_mcp_provider_refuses_a_package_cmd_would_split(windows):
    from app.mcp.registry.providers.open_mcp import OpenMCPProvider

    result, ran = _install(OpenMCPProvider(), _open_mcp_service(POISONED_PACKAGE))

    assert ran == []
    assert result.success is False
    assert "batch file" in result.error_message


def test_open_mcp_provider_reaches_npm_off_windows(posix):
    from app.mcp.registry.providers.open_mcp import OpenMCPProvider

    _, ran = _install(OpenMCPProvider(), _open_mcp_service(POISONED_PACKAGE))

    assert ran == [["npm", "install", "-g", POISONED_PACKAGE]]
