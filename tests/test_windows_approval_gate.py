"""
The Windows approval gate and the per-OS spelling of the approval command.

POSIX keeps the signing key behind a UID wall (root).  Windows has no second
UID for the same person, so the wall is the elevation boundary, and it exists
only under conditions the verifier has to check for: it cannot read the
signing key, it cannot replace the public key, and (for an administrator)
elevating asks a human every time.  When one is missing, no signature is
honored.

None of this needs Windows to run.  The OS-facing probes are small functions
replaced here; what is asserted is the decision taken from them, at the
surface that matters: whether a correctly signed escalation is honored.
"""
import json
import os
import subprocess
import sys
import time
from pathlib import Path
from types import SimpleNamespace

import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from app.config import scope_canonical as sc
from app.utils import ziya_approve

DELTA = {"ALLOW_COMMANDS": ["zz-not-in-any-floor"]}
ALWAYS_NOTIFY = {"EnableLUA": 1, "ConsentPromptBehaviorAdmin": 2,
                 "TypeOfAdminApprovalMode": None}
FILTERED_ADMIN = 3      # TokenElevationTypeLimited
STANDARD_USER = 1       # TokenElevationTypeDefault


def _write_keypair(folder: Path) -> Ed25519PrivateKey:
    key = Ed25519PrivateKey.generate()
    (folder / "approve_ed25519").write_bytes(key.private_bytes(
        serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
        serialization.NoEncryption()))
    (folder / "approve_ed25519.pub").write_bytes(key.public_key().public_bytes(
        serialization.Encoding.OpenSSH, serialization.PublicFormat.OpenSSH) + b"\n")
    return key


@pytest.fixture
def machine(monkeypatch, tmp_path):
    """A provisioned "Windows" machine whose key folder is a temp directory.

    The probes are real until a test calls ``wall()``: a temp directory is
    readable and writable by this process, which is exactly the broken wall.
    """
    folder = tmp_path / "Ziya"
    folder.mkdir()
    key = _write_keypair(folder)
    monkeypatch.setattr(sc, "_is_windows", lambda: True)
    monkeypatch.setattr(sc, "_windows_key_dir", lambda: str(folder))
    for name in (sc.PUBLIC_KEY_ENV_KEY, "ZIYA_APPROVE_PRIVKEY", "ZIYA_HOME",
                 "SUDO_USER", "ZIYA_APPROVE_CONFIG"):
        monkeypatch.delenv(name, raising=False)

    def wall(elevation=FILTERED_ADMIN, policy=None, readable=False, modifiable=False):
        monkeypatch.setattr(sc, "_readable", lambda p: readable)
        monkeypatch.setattr(sc, "_modifiable", lambda p: modifiable)
        monkeypatch.setattr(sc, "_win_token_elevation_type", lambda: elevation)
        monkeypatch.setattr(sc, "_win_uac_policy",
                            lambda: dict(ALWAYS_NOTIFY if policy is None else policy))

    return SimpleNamespace(folder=folder, key=key, wall=wall,
                           sig=sc.sign_delta(DELTA, private_key=key))


# ── the command string ───────────────────────────────────────────────────────

def test_the_approval_command_has_no_sudo_on_windows(monkeypatch):
    monkeypatch.setattr(sc, "_is_windows", lambda: False)
    assert sc.approve_command() == "sudo ziya-approve"
    assert sc.approve_command("--session") == "sudo ziya-approve --session"
    monkeypatch.setattr(sc, "_is_windows", lambda: True)
    assert sc.approve_command() == "ziya-approve"
    assert sc.approve_command("--task", "c1", "--project", "p1", "--all") == \
        "ziya-approve --task c1 --project p1 --all"
    assert sc.approve_command("--cli-task", "", None) == "ziya-approve --cli-task"


# ── where the trust anchor is ────────────────────────────────────────────────

def test_the_windows_key_folder_does_not_come_from_the_environment(monkeypatch):
    # A server's config env is laid over the inherited one at spawn, so a path
    # built from %ProgramFiles% could be pointed at a folder the agent wrote.
    for name in ("ProgramFiles", "ProgramW6432", "ProgramData", "SystemDrive"):
        monkeypatch.setenv(name, "/evil")
    assert "evil" not in sc._windows_key_dir()
    assert sc._windows_key_dir().endswith("Ziya")


def test_default_paths_follow_the_platform(machine):
    assert Path(sc.public_key_path()) == machine.folder / "approve_ed25519.pub"
    assert Path(sc.private_key_path()) == machine.folder / "approve_ed25519"


def test_posix_default_paths_are_unchanged(monkeypatch):
    monkeypatch.setattr(sc, "_is_windows", lambda: False)
    monkeypatch.delenv(sc.PUBLIC_KEY_ENV_KEY, raising=False)
    monkeypatch.delenv("ZIYA_APPROVE_PRIVKEY", raising=False)
    assert sc.public_key_path() == "/etc/ziya/approve_ed25519.pub"
    assert sc.private_key_path() == "/etc/ziya/approve_ed25519"


# ── the gate, at the surface: is a valid signature honored? ──────────────────

def test_a_valid_signature_is_honored_behind_an_intact_wall(machine):
    machine.wall()
    assert sc.anchor_block_reason() == ""
    assert sc.verify_delta_signature(DELTA, machine.sig) is True


def test_refused_when_the_verifier_can_read_the_signing_key(machine):
    # Real probes: the key sits in a temp folder this process can read, which
    # is what an elevated server, UAC off, or a widened ACL look like.
    assert "readable by this process" in sc.anchor_block_reason()
    assert sc.verify_delta_signature(DELTA, machine.sig) is False
    # The same signature verifies once the wall is there: the refusal above
    # was the gate, not a bad signature.
    machine.wall()
    assert sc.verify_delta_signature(DELTA, machine.sig) is True


def test_refused_when_the_verifier_can_replace_the_public_key(machine, monkeypatch):
    monkeypatch.setattr(sc, "_readable", lambda p: False)
    monkeypatch.setattr(sc, "_win_token_elevation_type", lambda: STANDARD_USER)
    before = sorted(p.name for p in machine.folder.iterdir())
    assert "writable by this process" in sc.anchor_block_reason()   # real probe
    assert sc.verify_delta_signature(DELTA, machine.sig) is False
    assert sorted(p.name for p in machine.folder.iterdir()) == before, \
        "the probe must not leave a file behind"


def test_modifiable_probe_catches_a_writable_folder_with_a_read_only_key(machine):
    pub = machine.folder / "approve_ed25519.pub"
    os.chmod(pub, 0o444)
    try:
        if os.access(pub, os.W_OK):
            pytest.skip("running as a user that ignores file modes")
        assert sc._modifiable(str(pub)) is True      # a file can be added beside it
    finally:
        os.chmod(pub, 0o644)


@pytest.mark.parametrize("policy, honored", [
    ({"EnableLUA": 1, "ConsentPromptBehaviorAdmin": 2}, True),    # Always notify
    ({"EnableLUA": 1, "ConsentPromptBehaviorAdmin": 1}, True),    # credentials
    ({"EnableLUA": 1, "ConsentPromptBehaviorAdmin": 5}, False),   # Windows default
    ({"EnableLUA": 1, "ConsentPromptBehaviorAdmin": None}, False),  # unset = default
    ({"EnableLUA": 1, "ConsentPromptBehaviorAdmin": 4}, False),   # no secure desktop
    ({"EnableLUA": 1, "ConsentPromptBehaviorAdmin": 0}, False),   # Never notify
    ({"EnableLUA": 0, "ConsentPromptBehaviorAdmin": 2}, False),   # UAC off
    ({"EnableLUA": 1, "ConsentPromptBehaviorAdmin": 5,
      "TypeOfAdminApprovalMode": 2}, True),                       # Administrator protection
])
def test_an_administrator_needs_elevation_that_always_asks(machine, policy, honored):
    full = {"EnableLUA": None, "ConsentPromptBehaviorAdmin": None,
            "TypeOfAdminApprovalMode": None, **policy}
    machine.wall(elevation=FILTERED_ADMIN, policy=full)
    assert sc.verify_delta_signature(DELTA, machine.sig) is honored
    assert (sc.anchor_block_reason() == "") is honored
    if not honored:
        assert "User Account Control" in sc.anchor_block_reason()


def test_a_standard_user_is_not_held_to_the_administrator_prompt_policy(machine):
    # Nothing to elevate into: their prompt asks for another account's
    # credentials whatever the administrator consent level is.
    weak = {"EnableLUA": 1, "ConsentPromptBehaviorAdmin": 5,
            "TypeOfAdminApprovalMode": None}
    machine.wall(elevation=STANDARD_USER, policy=weak)
    assert sc.verify_delta_signature(DELTA, machine.sig) is True
    # An account type that cannot be read is treated as an administrator.
    machine.wall(elevation=None, policy=weak)
    assert sc.verify_delta_signature(DELTA, machine.sig) is False


def test_every_verifier_goes_through_the_gate(machine):
    now = int(time.time())
    grant = json.dumps(sc.sign_session_grant(
        "nonce-1", DELTA, "os-credential", "me", now, private_key=machine.key))
    record = {"task_id": "b-1", "scope_hash": "h", "approved_by": "me",
              "approved_at": now}
    record["signature"] = sc.sign_approval_record(
        "b-1", "h", "me", now, private_key=machine.key)
    env = {"ALLOW_COMMANDS": "zz-not-in-any-floor"}
    env[sc.SIG_ENV_KEY] = sc.sign_delta(
        sc.compute_delta(sc.parse_env_scope(env)), private_key=machine.key)

    def verdicts():
        return (sc.verify_session_grant(DELTA, grant, "nonce-1"),
                sc.verify_approval_record(record),
                sc.is_env_scope_authorized(env))

    assert verdicts() == (False, False, False)      # real probes: no wall
    machine.wall()
    assert verdicts() == (True, True, True)


def test_an_anchor_the_operator_named_is_not_gated(machine, monkeypatch, tmp_path):
    # ZIYA_APPROVE_PUBKEY in the server's own environment is the operator's
    # choice of anchor on every OS (tests, non-standard installs).
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    (elsewhere / "k.pub").write_bytes((machine.folder / "approve_ed25519.pub").read_bytes())
    assert sc.verify_delta_signature(DELTA, machine.sig) is False    # default: gated
    monkeypatch.setenv(sc.PUBLIC_KEY_ENV_KEY, str(elsewhere / "k.pub"))
    assert sc.anchor_block_reason() == ""
    assert sc.verify_delta_signature(DELTA, machine.sig) is True


def test_posix_verification_is_untouched(machine, monkeypatch):
    monkeypatch.setattr(sc, "_is_windows", lambda: False)
    monkeypatch.setattr(sc, "windows_gate_status",
                        lambda: pytest.fail("the Windows gate ran on POSIX"))
    pub = str(machine.folder / "approve_ed25519.pub")
    assert sc.verify_delta_signature(DELTA, machine.sig, pub) is True
    assert sc.anchor_block_reason(pub) == ""


# ── ziya-approve on Windows ──────────────────────────────────────────────────

@pytest.fixture
def launcher(machine, monkeypatch):
    """ziya-approve run unelevated; records what it hands to the elevated copy."""
    calls = []
    monkeypatch.setattr(ziya_approve, "_windows_is_elevated", lambda: False)
    monkeypatch.setattr(ziya_approve, "_windows_relaunch_elevated",
                        lambda argv: calls.append(list(argv)) or 7)
    return SimpleNamespace(machine=machine, calls=calls)


def test_unelevated_signing_is_handed_to_an_elevated_copy(launcher):
    launcher.machine.wall()
    assert ziya_approve.main(["--session"]) == 7       # the elevated copy's exit code
    assert launcher.calls == [["--session"]]


def test_no_elevation_prompt_when_the_gate_is_not_intact(launcher, capsys):
    # Real probes: no wall.  Asking a human to elevate for a signature nothing
    # will honor teaches them to click through the prompt.
    assert ziya_approve.main(["--session"]) == 2
    assert launcher.calls == []
    assert "not honored on this machine" in capsys.readouterr().err


def test_unprovisioned_machine_is_told_the_windows_command(launcher, capsys):
    launcher.machine.wall()
    (launcher.machine.folder / "approve_ed25519.pub").unlink()
    assert ziya_approve.main([]) == 2
    assert launcher.calls == []
    err = capsys.readouterr().err
    assert "'ziya-approve --provision'" in err and "sudo" not in err


def test_provisioning_elevates_without_a_key_or_a_gate(launcher):
    for f in launcher.machine.folder.iterdir():
        f.unlink()
    assert ziya_approve.main(["--provision"]) == 7
    assert launcher.calls == [["--provision"]]


def test_read_only_modes_never_elevate(launcher, monkeypatch):
    monkeypatch.setattr(ziya_approve, "_list_audit", lambda root: 0)
    assert ziya_approve.main(["--list"]) == 0
    assert launcher.calls == []


def _escalated_config(folder: Path) -> Path:
    cfg = folder / "mcp_config.json"
    cfg.write_text(json.dumps(
        {"mcpServers": {"shell": {"env": {"ALLOW_COMMANDS": "zz-not-in-any-floor"}}}}))
    return cfg


def _signature_in(cfg: Path):
    return json.loads(cfg.read_text())["mcpServers"]["shell"]["env"].get(sc.SIG_ENV_KEY)


def test_yes_does_not_sign_on_windows(machine, monkeypatch, tmp_path, capsys):
    # Elevated on Windows, --yes would turn "accepted the elevation prompt"
    # into "signed", for a delta nobody was shown.
    cfg = _escalated_config(tmp_path)
    asked = []
    monkeypatch.setattr(ziya_approve, "_windows_is_elevated", lambda: True)
    monkeypatch.setattr(ziya_approve, "_confirm", lambda prompt: asked.append(prompt) or False)
    assert ziya_approve.main(["--yes", "--config", str(cfg)]) == 1
    assert asked, "the confirmation must still be asked"
    assert _signature_in(cfg) is None
    assert "--yes is not honored on Windows" in capsys.readouterr().err

    # ...and when the human does confirm, the same invocation signs.
    monkeypatch.setattr(ziya_approve, "_confirm", lambda prompt: True)
    assert ziya_approve.main(["--yes", "--config", str(cfg)]) == 0
    machine.wall()
    assert sc.verify_delta_signature(DELTA, _signature_in(cfg)) is True


def test_yes_still_skips_the_confirmation_on_posix(machine, monkeypatch, tmp_path):
    cfg = _escalated_config(tmp_path)
    monkeypatch.setattr(sc, "_is_windows", lambda: False)
    monkeypatch.setenv("ZIYA_APPROVE_PRIVKEY", str(machine.folder / "approve_ed25519"))
    monkeypatch.setattr(ziya_approve, "_confirm",
                        lambda prompt: pytest.fail("--yes must not prompt on POSIX"))
    assert ziya_approve.main(["--yes", "--config", str(cfg)]) == 0
    assert _signature_in(cfg)


def test_the_elevated_copy_acts_on_the_invoking_users_home(machine, monkeypatch, tmp_path):
    # A standard user elevates with an administrator's credentials, so the
    # elevated process is another account with another home.
    alice = tmp_path / "alice"
    (alice / ".ziya").mkdir(parents=True)
    monkeypatch.setenv("USERPROFILE", str(tmp_path / "admin"))
    monkeypatch.setenv("HOME", str(tmp_path / "admin"))
    monkeypatch.setattr(ziya_approve, "_windows_is_elevated", lambda: True)
    assert ziya_approve.main(["--show", "--user-home", str(alice)]) == 0
    assert os.environ["USERPROFILE"] == str(alice)
    assert ziya_approve._mcp_config_path() == alice / ".ziya" / "mcp_config.json"


def test_the_elevated_bootstrap_does_not_import_from_the_working_directory(tmp_path):
    # An approval is often started inside a project.  If that project has its
    # own ``app`` package, the elevated process must not import it.
    decoy = tmp_path / "project" / "app"
    decoy.mkdir(parents=True)
    (decoy / "__init__.py").write_text("raise SystemExit('imported the project app')\n")
    cfg = _escalated_config(tmp_path)
    app_root = str(Path(ziya_approve.__file__).resolve().parents[2])
    env = {k: v for k, v in os.environ.items() if not k.startswith("PYTHON")}
    res = subprocess.run(
        [sys.executable, "-I", "-c", ziya_approve._ELEVATED_BOOTSTRAP, app_root,
         "--show", "--config", str(cfg)],
        cwd=str(decoy.parent), input="\n", capture_output=True, text=True,
        timeout=120, env=env)
    assert "imported the project app" not in res.stdout + res.stderr
    assert res.returncode == 0, res.stderr
    assert "zz-not-in-any-floor" in res.stdout          # main() ran and showed the delta
    assert "Press Enter to close this window" in res.stdout
