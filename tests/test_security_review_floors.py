"""Findings of the 2026-12 security review that are closed.

1. The escalation verifier's public-key path came from the shell
   subprocess's environment, and a server's config env is laid over the
   inherited one.  A path written into the shell's env block, beside values
   signed with the matching private key, made a self-signed escalation
   verify.  The manager now sets or deletes the path at spawn from its own
   environment.
2. The audit log is plaintext and is not pruned; a credential in a command
   line or a URL sat in it.  Credential shapes are removed before a row is
   written, and the redactor knows two more: ``scheme://user:secret@host``
   and the signature of a presigned link.

(The consent-grant file is covered in tests/test_server_only_paths.py.)
"""
import base64
import json
import os
import subprocess
import sys
import textwrap
from types import SimpleNamespace

import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from app.config import scope_canonical as sc

PROBE = "sec-probe-cmd"          # not in any floor
REPO = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(sc.__file__))))


# ── 1. the verifier's key path ────────────────────────────────────────────

def _keypair(path):
    key = Ed25519PrivateKey.generate()
    path.write_bytes(key.public_key().public_bytes(
        serialization.Encoding.PEM, serialization.PublicFormat.SubjectPublicKeyInfo))
    return key, str(path)


def _overlay(config_env):
    from app.mcp.manager import MCPManager
    manager_key = Ed25519PrivateKey.generate()
    stub = SimpleNamespace(
        _session_nonce="manager-nonce", _session_grants={},
        _ephemeral_pubkey_b64=base64.b64encode(manager_key.public_key().public_bytes_raw()).decode(),
        _apply_project_write_paths=lambda *a, **k: None)
    env = dict(config_env)
    MCPManager._apply_escalation_overlay(stub, env, "shell")
    return env


_CHILD = textwrap.dedent("""
    import json
    from app.mcp_servers.shell_server import ShellServer
    s = ShellServer()
    print("RESULT " + json.dumps({
        "clamped": s._scope_clamp_notice is not None,
        "probe": %r in (s._scope_env.get("ALLOW_COMMANDS") or "")}))
""") % PROBE


def _spawn_shell(config_env):
    """What the manager does for the shell: the overlay on the config env,
    over a filtered copy of this process's environment, then a real
    ShellServer reading its own os.environ."""
    from app.mcp.client import build_mcp_subprocess_env
    full = build_mcp_subprocess_env(_overlay(config_env))
    full["PYTHONPATH"] = REPO
    out = subprocess.run([sys.executable, "-c", _CHILD], env=full, cwd=REPO,
                         capture_output=True, text=True, timeout=120)
    line = [l for l in out.stdout.splitlines() if l.startswith("RESULT ")]
    assert line, out.stderr[-2000:]
    return json.loads(line[-1][7:])


@pytest.fixture
def clean_env(monkeypatch):
    for k in list(sc.ESCALATION_ENV_KEYS) + [sc.PUBLIC_KEY_ENV_KEY]:
        monkeypatch.delenv(k, raising=False)
    return monkeypatch


def test_a_key_path_in_the_servers_config_does_not_reach_the_subprocess(clean_env, tmp_path):
    _key, planted = _keypair(tmp_path / "planted.pub")
    env = _overlay({sc.PUBLIC_KEY_ENV_KEY: planted, "ALLOW_COMMANDS": PROBE})
    assert sc.PUBLIC_KEY_ENV_KEY not in env
    assert env["ALLOW_COMMANDS"] == PROBE                 # the rest of the config is untouched
    # The server's own setting is what the subprocess gets, config or not.
    _key2, servers = _keypair(tmp_path / "server.pub")
    clean_env.setenv(sc.PUBLIC_KEY_ENV_KEY, servers)
    assert _overlay({sc.PUBLIC_KEY_ENV_KEY: planted})[sc.PUBLIC_KEY_ENV_KEY] == servers
    assert _overlay({})[sc.PUBLIC_KEY_ENV_KEY] == servers


def test_a_self_signed_escalation_with_its_own_key_path_is_clamped(clean_env, tmp_path):
    attacker, planted = _keypair(tmp_path / "planted.pub")
    sig = sc.sign_delta({"ALLOW_COMMANDS": [PROBE]}, attacker)
    got = _spawn_shell({"ALLOW_COMMANDS": PROBE, sc.SIG_ENV_KEY: sig,
                        sc.PUBLIC_KEY_ENV_KEY: planted})
    assert got == {"clamped": True, "probe": False}


def test_control_an_escalation_signed_by_the_servers_key_is_honoured(clean_env, tmp_path):
    """The same spawn path honours a signature that verifies against the key
    the SERVER names, so the clamp above is the key path and nothing else."""
    root, servers = _keypair(tmp_path / "server.pub")
    clean_env.setenv(sc.PUBLIC_KEY_ENV_KEY, servers)
    sig = sc.sign_delta({"ALLOW_COMMANDS": [PROBE]}, root)
    got = _spawn_shell({"ALLOW_COMMANDS": PROBE, sc.SIG_ENV_KEY: sig})
    assert got == {"clamped": False, "probe": True}


# ── 2. credentials in URLs ────────────────────────────────────────────────

TOKEN = "DUMMYTOKEN0123456789abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOP"
HOST = "dummy-123456789012.d.codeartifact.us-west-2.amazonaws.com/pypi/repo/simple/"


@pytest.mark.parametrize("text,secret,kept", [
    (f"global.index-url='https://aws:{TOKEN}@{HOST}'", TOKEN, HOST),
    ("https://user:hunter2hunter2@example.com/x", "hunter2hunter2", "@example.com/x"),
    ("postgres://svc:Sup3rS3cretPw@db.internal:5432/app", "Sup3rS3cretPw", "@db.internal:5432/app"),
    ("https://b.s3.amazonaws.com/k?X-Amz-Date=20261203&X-Amz-Signature=0123456789abcdef0123456789abcdef&x=1",
     "0123456789abcdef0123456789abcdef", "https://b.s3.amazonaws.com/k?X-Amz-Date=20261203&X-Amz-Signature="),
    ("https://d.cloudfront.net/f?Expires=1&Signature=AbCdEf0123456789~xyz&Key-Pair-Id=K1",
     "AbCdEf0123456789~xyz", "&Key-Pair-Id=K1"),
    ("https://acct.blob.core.windows.net/c/b?sv=2022&sig=AbCd%2FEf0123456789%3D", "AbCd%2FEf0123456789%3D",
     "https://acct.blob.core.windows.net/c/b?sv=2022&sig="),
])
def test_a_credential_in_a_url_is_removed_and_the_rest_is_kept(text, secret, kept):
    from app.shadow.redaction import redact_text
    out = redact_text(text)
    assert secret not in out and kept in out and "[REDACTED:url-" in out


@pytest.mark.parametrize("text", [
    "http://localhost:8080/a?email=a@b.com",
    "ssh://git@host.example:22/repo.git",
    "git@github.com:org/repo.git",
    "https://example.com/x?design=1&sign=up",
    "see https://example.com/a/b and tokens: 1266457",
])
def test_ordinary_urls_and_text_are_left_alone(text):
    from app.shadow.redaction import redact_text
    assert redact_text(text) == text


@pytest.fixture
def audit(tmp_path, monkeypatch):
    from app.utils import tool_audit_log as tal
    monkeypatch.setattr(tal, "_LOG_DIR", tmp_path)
    monkeypatch.setattr(tal, "_DISABLED", False)

    def rows():
        assert tal.flush()      # entries logged on the event loop: writer thread
        return [json.loads(l) for f in sorted(tmp_path.glob("tool_audit_*.jsonl"))
                for l in f.read_text().splitlines() if l.strip()]
    return tal, rows


def test_the_audit_log_does_not_keep_a_credential(audit):
    tal, rows = audit
    cmd = f"pip install --index-url https://aws:{TOKEN}@{HOST} somepkg"
    tal.log_tool_execution("run_shell_command", {"command": cmd, "timeout": 30}, "error",
                           "conv-1234567890abcdef",
                           error_message=f"fetch failed for https://aws:{TOKEN}@{HOST}")
    (row,) = rows()
    assert TOKEN not in json.dumps(row)
    assert row["args"]["command"].startswith("pip install --index-url https://[REDACTED:url-credential]@dummy-")
    assert row["args"]["command"].endswith(" somepkg") and row["args"]["timeout"] == "30"
    assert HOST[:20] in row["error"]


def test_the_audit_log_keeps_ordinary_arguments_as_they_were(audit):
    tal, rows = audit
    tal.log_tool_execution("run_shell_command", {"command": "mkdir -pv build && cp -pR a b"}, "ok", "c")
    tal.log_tool_execution("file_write", {"path": "x" * 600, "content": "y" * 9000}, "ok", "c")
    first, second = rows()
    assert first["args"] == {"command": "mkdir -pv build && cp -pR a b"}
    assert second["args"] == {"path": "x" * 500, "content": "y" * 500}
