"""ZIYA_MODE is decided by the entry point, never inherited.

`ziya shadow` (and every other CLI subcommand) sets ZIYA_MODE=chat in its
own process.  The shadow host then exec'd the wrapped shell with a copy of
that environment, so a `ziya` server started inside a shadow terminal ran
in chat mode: the "CLI MODE OPTIMIZATIONS" prompt block reached browser
sessions and server logging dropped to WARNING.

Two hops, both asserted:
  * the shadow host does not hand ZIYA_MODE to the wrapped command;
  * a server-mode start ignores an inherited ZIYA_MODE=chat.
"""
import os
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def _mode_after_import(argv, inherited):
    env = {k: v for k, v in os.environ.items() if k != "ZIYA_MODE"}
    if inherited is not None:
        env["ZIYA_MODE"] = inherited
    env["PYTHONPATH"] = str(ROOT) + os.pathsep + env.get("PYTHONPATH", "")
    code = ("import sys, os; sys.argv = %r; import app.main; "
            "print('MODE=' + os.environ.get('ZIYA_MODE', '<unset>'))" % (argv,))
    out = subprocess.run([sys.executable, "-c", code], env=env, cwd=str(ROOT),
                         capture_output=True, text=True, timeout=120)
    assert out.returncode == 0, out.stderr[-2000:]
    return [l for l in out.stdout.splitlines() if l.startswith("MODE=")][-1][5:]


def test_server_start_ignores_an_inherited_chat_mode():
    assert _mode_after_import(["ziya"], "chat") == "server"
    assert _mode_after_import(["ziya", "--port", "7000"], "chat") == "server"


def test_cli_commands_still_get_chat_mode():
    # Positive control: the guard must not have broken the CLI.
    assert _mode_after_import(["ziya", "chat"], None) == "chat"
    assert _mode_after_import(["ziya", "--cli"], "chat") == "chat"


def test_a_server_start_with_no_inherited_mode_sets_nothing_odd():
    assert _mode_after_import(["ziya"], None) in ("<unset>", "server")


def test_shadow_child_env_drops_the_hosts_cli_mode(monkeypatch):
    from app.shadow import pty_host
    monkeypatch.setenv("ZIYA_MODE", "chat")
    monkeypatch.setenv("ZIYA_LOG_LEVEL", "WARNING")
    monkeypatch.setenv("ZIYA_MODEL", "keep-me")
    env = pty_host.child_env("sess-1")
    assert "ZIYA_MODE" not in env
    assert "ZIYA_LOG_LEVEL" not in env
    assert env["ZIYA_MODEL"] == "keep-me"
    assert env["ZIYA_SHADOW_SESSION"] == "sess-1"


def test_shadow_child_env_keeps_a_log_level_the_user_chose(monkeypatch):
    from app.shadow import pty_host
    monkeypatch.setenv("ZIYA_LOG_LEVEL", "DEBUG")
    assert pty_host.child_env("s")["ZIYA_LOG_LEVEL"] == "DEBUG"


def test_spawn_uses_child_env():
    src = (ROOT / "app" / "shadow" / "pty_host.py").read_text()
    spawn = src[src.index("def spawn(self)"):]
    spawn = spawn[:spawn.index("self.child_pid")]
    assert "child_env(self.entry.session_id)" in spawn
    assert "dict(os.environ)" not in spawn


def test_the_cli_prompt_block_follows_the_mode(monkeypatch):
    from app.extensions.prompt_extensions.cli_extensions import cli_mode_optimizations
    monkeypatch.setenv("ZIYA_MODE", "server")
    assert cli_mode_optimizations("base", {}) == "base"
    monkeypatch.setenv("ZIYA_MODE", "chat")
    assert "CLI MODE OPTIMIZATIONS" in cli_mode_optimizations("base", {})
