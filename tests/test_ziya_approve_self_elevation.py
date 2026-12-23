"""
``ziya-approve`` run as a normal user re-runs itself under sudo.

Reported 2026-12-17 on a Builder Toolbox install: ``sudo ziya-approve`` was
"command not found" (sudo resets PATH to secure_path), and the shim's full
path failed as root ("doesn't appear to be associated with any tool": the
shim looks the tool up under $HOME).  The command a user types is now
``ziya-approve``; it hands sudo its own absolute path.
"""
import json
import os
import sys
from types import SimpleNamespace

import pytest

from app.config import scope_canonical as sc
from app.utils import ziya_approve


def _cfg(folder, env):
    path = folder / "mcp_config.json"
    path.write_text(json.dumps({"mcpServers": {"shell": {"env": env}}}))
    return path


@pytest.fixture
def unreadable_key(tmp_path, monkeypatch):
    """A provisioned machine as the normal user sees it: the key is there
    and cannot be read."""
    key = tmp_path / "approve_ed25519"
    key.write_text("x")
    key.chmod(0)
    if os.access(key, os.R_OK):
        key.chmod(0o600)
        pytest.skip("running as a user that ignores file modes")
    monkeypatch.setattr(sc, "_is_windows", lambda: False)
    monkeypatch.setenv("ZIYA_APPROVE_PRIVKEY", str(key))
    yield key
    key.chmod(0o600)


@pytest.fixture
def sudo(monkeypatch, tmp_path):
    """Records what would be exec'd; a terminal is present unless a test says not."""
    calls = []
    binary = tmp_path / "sbin" / "sudo"
    binary.parent.mkdir()
    binary.write_text("#!/bin/sh\n")
    monkeypatch.setattr(ziya_approve.shutil, "which",
                        lambda name, *a, **k: str(binary) if name == "sudo" else None)
    monkeypatch.setattr(ziya_approve, "_exec_sudo", lambda cmd: calls.append(list(cmd)) or 7)
    monkeypatch.setattr(ziya_approve, "_has_terminal", lambda: True)
    return SimpleNamespace(calls=calls, path=str(binary))


def test_the_command_a_user_is_told_to_type_has_no_sudo(monkeypatch):
    monkeypatch.setattr(sc, "_is_windows", lambda: False)
    assert sc.approve_command("--provision") == "ziya-approve --provision"


def test_plain_ziya_approve_hands_sudo_its_own_absolute_path(
        unreadable_key, sudo, monkeypatch, tmp_path):
    venv = tmp_path / "venv"
    (venv / "bin").mkdir(parents=True)
    script = venv / "bin" / "ziya-approve"
    script.write_text("#!/bin/sh\n")
    script.chmod(0o755)
    monkeypatch.setattr(sys, "prefix", str(venv))
    monkeypatch.setenv("ZIYA_HOME", str(tmp_path / "zh"))

    assert ziya_approve.main(["--session"]) == 7        # sudo's exit code
    [cmd] = sudo.calls
    # Nothing sudo has to find on PATH or under HOME; ZIYA_HOME rides along
    # as an argument because sudo resets the environment.
    assert cmd == [sudo.path, str(script), "--session",
                   "--ziya-home", str(tmp_path / "zh")]


def test_no_sudo_without_a_terminal(unreadable_key, sudo, monkeypatch, capsys):
    # The agent's shell tool: piped stdin, no controlling TTY.
    monkeypatch.setattr(ziya_approve, "_has_terminal", lambda: False)
    assert ziya_approve.main(["--yes"]) == 2
    assert sudo.calls == []
    assert "terminal" in capsys.readouterr().err


def test_non_root_provision_goes_to_sudo(sudo, monkeypatch):
    monkeypatch.setattr(sc, "_is_windows", lambda: False)
    monkeypatch.setattr(os, "geteuid", lambda: 1000)
    monkeypatch.setattr(ziya_approve, "_provision",
                        lambda force: pytest.fail("provisioned as non-root"))
    assert ziya_approve.main(["--provision"]) == 7
    assert sudo.calls[0][-1] == "--provision" or "--provision" in sudo.calls[0]


def test_read_only_modes_never_ask_for_root(unreadable_key, sudo, tmp_path, capsys):
    cfg = _cfg(tmp_path, {"ALLOW_COMMANDS": "zz-not-in-any-floor"})
    assert ziya_approve.main(["--show", "--config", str(cfg)]) == 0
    assert sudo.calls == []
    assert "zz-not-in-any-floor" in capsys.readouterr().out   # --show did run


def test_root_does_not_relaunch(unreadable_key, sudo, monkeypatch, tmp_path, capsys):
    monkeypatch.setattr(os, "geteuid", lambda: 0)
    cfg = _cfg(tmp_path, {})
    assert ziya_approve.main(["--config", str(cfg)]) == 0
    assert sudo.calls == []
    assert "Nothing to approve" in capsys.readouterr().out


def test_unprovisioned_machine_is_told_what_to_run_without_a_sudo_prompt(
        sudo, monkeypatch, tmp_path, capsys):
    monkeypatch.setattr(sc, "_is_windows", lambda: False)
    monkeypatch.setenv("ZIYA_APPROVE_PRIVKEY", str(tmp_path / "absent"))
    cfg = _cfg(tmp_path, {"ALLOW_COMMANDS": "zz-not-in-any-floor"})
    assert ziya_approve.main(["--yes", "--config", str(cfg)]) == 2
    assert sudo.calls == []
    err = capsys.readouterr().err
    assert "Run 'ziya-approve --provision' first" in err and "sudo ziya-approve" not in err


def test_the_root_copy_acts_on_the_forwarded_ziya_home(monkeypatch, tmp_path, capsys):
    zh = tmp_path / "zh"
    zh.mkdir()
    _cfg(zh, {"ALLOW_COMMANDS": "zz-not-in-any-floor"})
    monkeypatch.setattr(sc, "_is_windows", lambda: False)
    monkeypatch.setattr(os, "geteuid", lambda: 0)
    for name in ("ZIYA_HOME", "ZIYA_APPROVE_CONFIG", "SUDO_USER"):
        monkeypatch.delenv(name, raising=False)
    assert ziya_approve.main(["--show", "--ziya-home", str(zh)]) == 0
    assert "zz-not-in-any-floor" in capsys.readouterr().out
