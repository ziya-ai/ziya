"""The shell tool's command set on Windows.

The shell tool never runs PowerShell or cmd.exe.  It starts executables
itself and takes its POSIX tools from Git for Windows, so "the Windows
command set" is two separate things:

* what is ALLOWED: the POSIX floor plus a few native programs
  (``shell_config.platform_allowed_commands``).  They are part of the base
  config, so the privilege floor admits them without a signature and the
  enforcer accepts them.
* what is ADVERTISED: allowed commands with no program on this host are
  left out of the tool description, read from PATH at startup.  They stay
  allowed.

Everything here runs on every platform: Windows is simulated by patching
the module's platform switch and its PATH lookup, never by running a
command.
"""
import asyncio
import os
import sys

import pytest

from app.config import scope_canonical, shell_config
from app.mcp_servers import shell_server

NATIVE = ["where", "tasklist", "findstr", "systeminfo"]

# Each either runs text the allowlist never parses or has a mutating mode
# behind the same command word.
NEVER_IN_THE_FLOOR = [
    "powershell", "pwsh", "cmd", "wsl",
    "certutil", "reg", "sc", "schtasks", "wmic", "net", "ipconfig", "taskkill",
]


def _fake_path(name: str) -> str:
    """An absolute path on whichever platform runs the test."""
    return os.path.join(os.path.abspath(os.sep), "fake", name + ".exe")


def _tool_description(server) -> str:
    """The run_shell_command description, as the model receives it."""
    reply = asyncio.run(server.handle_request(
        {"jsonrpc": "2.0", "id": 1, "method": "tools/list"}))
    return reply["result"]["tools"][0]["description"]


def _advertised(description: str) -> set:
    """The entries of the 'Allowed commands:' list in *description*."""
    listed = description.split("Allowed commands: ", 1)[1]
    listed = listed.split(". On this Windows host", 1)[0]
    listed = listed.split(". This Windows host", 1)[0]
    return {entry.strip() for entry in listed.split(",")}


@pytest.fixture
def windows_floor(monkeypatch):
    """The base config as it is built on Windows."""
    commands = [c for c in shell_config.DEFAULT_SHELL_CONFIG["allowedCommands"]
                if c not in NATIVE]
    monkeypatch.setitem(
        shell_config.DEFAULT_SHELL_CONFIG, "allowedCommands",
        commands + shell_config.platform_allowed_commands("win32"))


@pytest.fixture
def posix_floor(monkeypatch):
    """The base config as it is built off Windows."""
    monkeypatch.setitem(
        shell_config.DEFAULT_SHELL_CONFIG, "allowedCommands",
        [c for c in shell_config.DEFAULT_SHELL_CONFIG["allowedCommands"]
         if c not in NATIVE])


@pytest.fixture
def windows_host(monkeypatch):
    """Make shell_server behave as on Windows with the given programs installed.

    Returns a function taking the installed command words and whether Git
    for Windows is present.
    """
    def install(installed, git_for_windows=True):
        monkeypatch.setattr(shell_server, "_IS_WINDOWS", True)
        monkeypatch.setattr(
            shell_server, "_git_usr_bin",
            lambda: _fake_path("usr_bin") if git_for_windows else None)
        monkeypatch.setattr(
            shell_server, "resolve_executable",
            lambda command, path=None: _fake_path(command) if command in installed else command)
    return install


# -- what is allowed ----------------------------------------------------------

def test_native_programs_are_added_on_windows_only():
    assert set(NATIVE) <= set(shell_config.platform_allowed_commands("win32"))
    assert shell_config.platform_allowed_commands("linux") == []
    assert shell_config.platform_allowed_commands("darwin") == []
    base = shell_config.DEFAULT_SHELL_CONFIG["allowedCommands"]
    for command in NATIVE:
        assert (command in base) is (sys.platform == "win32"), command


def test_nothing_that_runs_unparsed_text_or_mutates_is_added():
    added = set(shell_config.platform_allowed_commands("win32"))
    assert added, "positive control: Windows adds something"
    assert not added & set(NEVER_IN_THE_FLOOR)
    assert not set(shell_config.DEFAULT_SHELL_CONFIG["allowedCommands"]) & set(NEVER_IN_THE_FLOOR)


def test_native_programs_are_inside_the_floor_and_reach_the_enforcer(windows_floor):
    """Signer, status API and enforcer all derive from the base config."""
    env = {"ALLOW_COMMANDS": ",".join(NATIVE)}
    assert scope_canonical.compute_delta(scope_canonical.parse_env_scope(env)) == {}
    assert scope_canonical.is_env_scope_authorized(env)
    assert set(NATIVE) <= scope_canonical._task_shell_floor()

    server = shell_server.ShellServer(env={})
    for command in ("where git",
                    'tasklist /FI "IMAGENAME eq python.exe"',
                    'findstr /s /i "TODO" *.py',
                    "systeminfo",
                    "tasklist | findstr python"):
        assert server.is_command_allowed(command) == (True, ""), command
    for command in ("powershell -Command Get-ChildItem", "pwsh -c ls", "Get-ChildItem",
                    "cmd /c dir", "taskkill /F /PID 1", "reg query HKLM", "wsl ls"):
        assert server.is_command_allowed(command)[0] is False, command


def test_native_programs_are_an_escalation_off_windows(posix_floor):
    env = {"ALLOW_COMMANDS": "where,tasklist"}
    delta = scope_canonical.compute_delta(scope_canonical.parse_env_scope(env))
    assert delta == {"ALLOW_COMMANDS": ["tasklist", "where"]}
    server = shell_server.ShellServer(env={})
    assert server.is_command_allowed("where git")[0] is False
    assert server.is_command_allowed("which git")[0] is True


# -- what is advertised -------------------------------------------------------

def test_uninstalled_commands_are_left_out_of_the_tool_description(windows_floor, windows_host):
    windows_host({"ls", "grep", "where", "netstat", "git"})
    server = shell_server.ShellServer(env={})
    description = _tool_description(server)
    advertised = _advertised(description)

    assert {"ls", "grep", "where", "netstat"} <= advertised
    # Shell syntax and in-process builtins are not files; never probed.
    assert {"for", "while", "cd", "read", "[["} <= advertised
    assert not {"lsof", "dig", "bc", "tasklist", "npx jest"} & advertised
    assert "PowerShell" in description and "Git for Windows" in description

    # Left out of the description, not out of the allowlist.
    assert "lsof" in server.allowed_commands
    assert server.is_command_allowed("lsof -i :8080") == (True, "")


def test_a_multi_word_entry_follows_its_command_word(windows_floor, windows_host):
    windows_host({"ls", "npx"})
    advertised = _advertised(_tool_description(shell_server.ShellServer(env={})))
    assert "npx jest" in advertised
    assert "lsof" not in advertised


def test_nothing_is_hidden_when_git_for_windows_is_missing(windows_floor, windows_host):
    """Then nearly everything is missing, and the note says that instead."""
    windows_host({"where"}, git_for_windows=False)
    description = _tool_description(shell_server.ShellServer(env={}))
    assert {"ls", "lsof", "where"} <= _advertised(description)
    assert "Git for Windows, which was not found" in description


def test_nothing_is_hidden_off_windows(posix_floor, monkeypatch):
    monkeypatch.setattr(shell_server, "_IS_WINDOWS", False)
    monkeypatch.setattr(shell_server, "resolve_executable", lambda command, path=None: command)
    description = _tool_description(shell_server.ShellServer(env={}))
    assert {"ls", "lsof", "dig", "bc"} <= _advertised(description)
    assert "Windows" not in description


def test_missing_commands_reads_the_childs_path(tmp_path, monkeypatch):
    """Unpatched lookup: a program only in Git's usr\\bin counts as installed."""
    usr_bin = tmp_path / "Git" / "usr" / "bin"
    usr_bin.mkdir(parents=True)
    (usr_bin / "ls.EXE").write_text("")
    system32 = tmp_path / "System32"
    system32.mkdir()
    (system32 / "where.EXE").write_text("")
    monkeypatch.setattr(sys, "platform", "win32")
    monkeypatch.setenv("PATHEXT", ".EXE")
    monkeypatch.setenv("PATH", str(system32))
    monkeypatch.setattr(shell_server, "_git_usr_bin", lambda: str(usr_bin))

    missing = shell_server._missing_commands(
        ["ls", "where", "lsof", "npx jest", "for", "cd", "[["])
    assert missing == {"lsof", "npx"}
