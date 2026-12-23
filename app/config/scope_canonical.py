"""
Canonical scope serialization + escalation-delta computation + Ed25519
signature verification for Ziya's escalation-config integrity control.

This module is the SINGLE shared definition imported by BOTH:
  - the verifier  (mcp_servers/shell_server.py, at subprocess init), and
  - the signer    (the root-invoked `ziya-approve` CLI).

The two MUST agree byte-for-byte on (a) which fields are privilege-bearing,
(b) what the default "floor" is, and (c) the canonical JSON encoding -- or
every signature fails to verify. Keeping it in one module IS the enforcement
of that agreement (design doc section 4.0 / section 8 Q4).

Security model (docs/ASR/task-authorization-design.md section 4.0):
  - Escalations beyond the floor take effect ONLY if accompanied by a valid
    Ed25519 signature over the *exact* escalation delta, made by the root-owned
    private key (/etc/ziya/approve_ed25519). Verification uses the
    world-readable public key (/etc/ziya/approve_ed25519.pub) -- the agent
    reading the public key is harmless.
  - Absent / invalid signature, or a delta that is not covered by the signed
    one -> escalations are dropped and policy falls back to the floor.
  - A plain signature covers exactly its delta.  A *bundled* signature
    (``v2.<signed delta>.<signature>``, see rebind_signature) covers any
    subset of the delta root signed, so removing one signed privilege keeps
    the rest live.  It is a repackaged root signature, never a new one, and
    can authorize nothing root did not sign.
  - An EMPTY delta (config at or within the floor -- including narrowing) needs
    NO signature and is applied live. Only privilege *increments* require
    approval. This is what keeps the shell-config / write-policy GUIs live for
    everyday edits.
"""

import base64
import json
import os
import sys
from pathlib import Path
from typing import Any, Dict, Optional, Tuple

# Public verification key. Overridable via env for tests / non-standard installs;
# the default sits beside the root-owned private key in the root-owned dir.
_DEFAULT_PUBLIC_KEY_PATH = "/etc/ziya/approve_ed25519.pub"
_DEFAULT_PRIVATE_KEY_PATH = "/etc/ziya/approve_ed25519"

# Names the public verification key (tests, non-standard installs).  For a
# server subprocess the manager sets or deletes it at spawn from its own
# environment (MCPManager._apply_escalation_overlay): the path is the
# verifier's trust anchor, so it must not come from the server's config.
PUBLIC_KEY_ENV_KEY = "ZIYA_APPROVE_PUBKEY"


def public_key_path() -> str:
    """Resolve the public-key path at call time (not import time).

    Reading ``ZIYA_APPROVE_PUBKEY`` here rather than binding it to a module
    constant at import lets the location be overridden after import (tests,
    non-standard installs) and avoids a frozen-at-import coupling bug.
    """
    override = os.environ.get(PUBLIC_KEY_ENV_KEY)
    return override if override is not None else _default_public_key_path()


def private_key_path() -> str:
    """Resolve the root-owned private-key path at call time.

    Only the root-invoked signer (``ziya-approve``) ever reads this; the normal
    user / agent gets PermissionError on the ``root:root 0600`` file. Override
    via ``ZIYA_APPROVE_PRIVKEY`` for tests / non-standard installs.
    """
    override = os.environ.get("ZIYA_APPROVE_PRIVKEY")
    return override if override is not None else _default_private_key_path()


def approve_command(*args: Any) -> str:
    """The approval command as a human types it: ``ziya-approve ...``.

    The same on every OS, with no ``sudo`` prefix: ``ziya-approve`` asks for
    the privilege itself, through sudo on POSIX and a User Account Control
    prompt on Windows.  A hand-typed ``sudo ziya-approve`` fails wherever the
    command is on the user's PATH only (sudo resets PATH to ``secure_path``),
    which is every launcher-based install.  Every message that tells a user
    what to run is built here.
    """
    return " ".join(["ziya-approve", *[str(a) for a in args if a]])


_KEY_FILE = "approve_ed25519"


def _is_windows() -> bool:
    return sys.platform == "win32"


def _windows_key_dir() -> str:
    r"""The machine-wide key directory on Windows: ``<Program Files>\Ziya``.

    Read from HKLM, not from %ProgramFiles%: a server's config env is laid
    over the inherited one at spawn, so an environment variable can be set by
    whatever can write mcp_config.json, and the verifier's trust anchor must
    not be.  Program Files rather than ProgramData because a standard user
    cannot create entries there, so a public key cannot be planted before an
    administrator provisions one.
    """
    try:
        import winreg
        with winreg.OpenKey(
            winreg.HKEY_LOCAL_MACHINE,
            r"SOFTWARE\Microsoft\Windows\CurrentVersion",
            0, winreg.KEY_READ | winreg.KEY_WOW64_64KEY,
        ) as key:
            for name in ("ProgramW6432Dir", "ProgramFilesDir"):
                try:
                    value, _ = winreg.QueryValueEx(key, name)
                except OSError:
                    continue
                if value:
                    return os.path.join(str(value), "Ziya")
    except Exception:  # noqa: BLE001 - fall through to the fixed default
        pass
    return r"C:\Program Files\Ziya"


def _default_public_key_path() -> str:
    if _is_windows():
        return os.path.join(_windows_key_dir(), _KEY_FILE + ".pub")
    return _DEFAULT_PUBLIC_KEY_PATH


def _default_private_key_path() -> str:
    if _is_windows():
        return os.path.join(_windows_key_dir(), _KEY_FILE)
    return _DEFAULT_PRIVATE_KEY_PATH

# Env var that carries a pre-existing root-minted signature into the subprocess.
SIG_ENV_KEY = "ZIYA_SCOPE_SIG"

# Parent-authoritative channel carrying the project's *unsigned* write policy
# (safe_write_paths + allowed_write_patterns) into the shell subprocess.
#
# Deliberately NOT in _LIST_FIELDS / ESCALATION_ENV_KEYS, so strip_escalations
# never clamps it and it needs no root signature: it grants the shell exactly
# the paths the project writePolicy already grants file_write (which honors
# that policy unsigned, in the trusted parent). Extending the same set to shell
# commands is consistency, not new trust — the agent can already place
# arbitrary bytes at those paths via file_write.
#
# Forgery resistance does NOT come from the signature gate; it comes from the
# manager ALWAYS setting-or-deleting this key at spawn from the freshly
# decrypted project.json (which the agent cannot edit — it is ALE-encrypted and
# the subprocess has no KEK). A value hand-written into mcp_config.json is
# overwritten before the subprocess sees it. See manager._apply_project_write_paths.
PROJECT_WRITE_PATHS_ENV_KEY = "ZIYA_PROJECT_WRITE_PATHS"

# Companion to PROJECT_WRITE_PATHS_ENV_KEY: carries the project's
# direct_write_mode to the shell, and only the value "all_files". Same trust
# argument and the same set-or-delete discipline in the manager: file_write
# already writes any project file under that mode, so letting cp/mv/rm do so
# grants nothing new. Not in _LIST_FIELDS / ESCALATION_ENV_KEYS.
PROJECT_DIRECT_WRITE_MODE_ENV_KEY = "ZIYA_PROJECT_DIRECT_WRITE_MODE"

# Privilege-bearing list-valued env fields. Anything NOT named here is not gated
# (descriptions, timeouts, view prefs, etc. flow freely).
_LIST_FIELDS = (
    "ALLOW_COMMANDS",
    "SAFE_WRITE_PATHS",
    "ALLOWED_WRITE_PATTERNS",
    "ALLOWED_INTERPRETERS",
    "SAFE_GIT_OPERATIONS",
)
# ALWAYS_BLOCKED_COMMANDS is deliberately excluded: it is a hardcoded floor,
# additions only restrict, and removals are ignored downstream -- so it can never
# be an escalation. YOLO_MODE is handled separately (boolean).

# The complete set of env vars that carry privilege state across the
# parent -> shell-subprocess boundary, plus the signature that authorizes them.
# This is the SINGLE SOURCE OF TRUTH for "which env keys are escalation-bearing":
# the parent (mcp/manager.py) forwards exactly these with task-override
# precedence, and the verifier (shell_server) gates exactly these. Forwarding the
# signature (ZIYA_SCOPE_SIG) alongside the values it covers is mandatory -- a
# task that sets escalation values without its matching signature reaching the
# subprocess would verify against a stale/absent signature and be dropped to the
# floor even though it was legitimately approved.
ESCALATION_ENV_KEYS = _LIST_FIELDS + (
    "YOLO_MODE",
    SIG_ENV_KEY,
    # Ephemeral session-grant transport (design: runtime consent tier). The
    # nonce is minted per server-start by the manager and forwarded so the
    # subprocess can bind a grant to THIS server lifetime; the grant is the
    # base64 JSON session-grant record. Both are escalation-bearing in the
    # sense that they participate in the spawn-time gate, so they ride the
    # same forwarding path as ZIYA_SCOPE_SIG.
    "ZIYA_SESSION_NONCE",
    "ZIYA_SESSION_GRANT",
)

# Env var carrying the current server-start nonce, and the session-grant record.
SESSION_NONCE_ENV_KEY = "ZIYA_SESSION_NONCE"
SESSION_GRANT_ENV_KEY = "ZIYA_SESSION_GRANT"

# Provider name for grants minted IN-PROCESS by the interactive CLI. Its trust
# anchor is NOT the root signing key but a per-manager-process ephemeral key
# (generated at manager init, never written to disk). That key is unreadable to
# the agent for the same reason the GUI's key is unreadable without sudo — here
# by process isolation rather than file perms: the model runs inside the shell
# subprocess and cannot read the parent CLI's memory. The mint call lives only
# in the TTY-stdin `/shell` handler, so "a human typed it" is the gate.
EPHEMERAL_PROVIDER = "cli-ephemeral"
# base64 raw-32-byte Ed25519 PUBLIC half, injected by the manager at spawn so
# the subprocess can verify cli-ephemeral grants. The agent cannot set it.
EPHEMERAL_PUBKEY_ENV_KEY = "ZIYA_EPHEMERAL_PUBKEY"


def _floor() -> Dict[str, set]:
    """The default privilege floor, derived from the canonical config sources.

    Computed (not duplicated) so it cannot drift from the real defaults.
    ALLOW_COMMANDS floor includes the destructive commands and interpreters that
    shell_server unconditionally adds to its allowlist (they are gated by the
    write-policy path-checker, not by the command allowlist), so requesting them
    is not a command-allowlist escalation.

    The floor MUST be plugin-independent. The three parties to the signature
    gate compute it in different process contexts: the signer (ziya_approve)
    does not initialize plugins, the shell_server enforcer registers only
    the shell-config providers, and the web server (status API) runs the
    full init. Using the plugin-merged config here made the
    status API compute a different delta than the bytes that were actually
    signed, producing a false "unsigned escalation" banner even though the
    enforcer accepted the signature. Use the base config so all three agree.
    """
    from app.config.shell_config import get_base_shell_config
    from app.config.write_policy import DEFAULT_WRITE_POLICY

    cfg = get_base_shell_config()
    return {
        "ALLOW_COMMANDS": (
            set(cfg["allowedCommands"])
            | set(DEFAULT_WRITE_POLICY.get("destructive_commands", []))
            | set(DEFAULT_WRITE_POLICY.get("allowed_interpreters", []))
        ),
        "SAFE_WRITE_PATHS": set(DEFAULT_WRITE_POLICY.get("safe_write_paths", [])),
        "ALLOWED_WRITE_PATTERNS": set(DEFAULT_WRITE_POLICY.get("allowed_write_patterns", [])),
        "ALLOWED_INTERPRETERS": set(DEFAULT_WRITE_POLICY.get("allowed_interpreters", [])),
        "SAFE_GIT_OPERATIONS": set(cfg["safeGitOperations"]),
    }


def parse_env_scope(env: Dict[str, str]) -> Dict[str, Any]:
    """Extract the privilege-bearing values from a subprocess env mapping."""
    scope: Dict[str, Any] = {}
    for key in _LIST_FIELDS:
        raw = (env.get(key) or "").strip()
        if raw:
            scope[key] = [v.strip() for v in raw.split(",") if v.strip()]
    yolo = (env.get("YOLO_MODE") or "false").strip().lower()
    scope["YOLO_MODE"] = yolo in ("true", "1", "yes")
    return scope


def compute_delta(scope: Dict[str, Any]) -> Dict[str, Any]:
    """Return only the escalations beyond the floor.

    An empty dict means "no escalation" (apply live, no signature needed).
    List entries are sorted so the canonical form is order-independent.
    """
    floor = _floor()
    delta: Dict[str, Any] = {}
    for key in _LIST_FIELDS:
        requested = scope.get(key, [])
        extra = [v for v in requested if v not in floor[key]]
        if extra:
            delta[key] = sorted(set(extra))
    if scope.get("YOLO_MODE"):
        delta["YOLO_MODE"] = True
    return delta


def canonical(delta: Dict[str, Any]) -> bytes:
    """The exact bytes that get signed/verified. Both sides MUST use this."""
    return json.dumps(delta, sort_keys=True, separators=(",", ":")).encode("utf-8")


# ── Windows: the approval gate ────────────────────────────────────────────────
# POSIX rests on a UID wall: the signing key is root's, and becoming root is an
# OS authentication.  Windows has no second UID for the same person; its wall
# is the elevation boundary.  The key is readable by SYSTEM and Administrators
# only, and a process gets an Administrators token only through a User Account
# Control prompt.  That wall exists only under conditions POSIX gets for free,
# so the verifier checks them and honors no signature when one is missing:
#   1. this process cannot read the signing key (it is not elevated, UAC is
#      on, the key's ACL is intact);
#   2. this process cannot replace the public key it verifies with;
#   3. if this user is an administrator, elevating asks a human every time, on
#      the secure desktop: UAC at "Always notify" (consent or credentials), or
#      Administrator protection.  The default UAC level elevates Windows' own
#      programs without asking and "Never notify" elevates everything without
#      asking; under either, an unelevated process can become elevated with
#      no prompt, which is no wall.
# A standard user has no administrator token to elevate into: their prompt
# asks for another account's credentials, so (3) does not apply to them.

_UAC_POLICY_KEY = r"SOFTWARE\Microsoft\Windows\CurrentVersion\Policies\System"
_TOKEN_ELEVATION_DEFAULT = 1    # no linked token: a standard user


def _win_uac_policy() -> Dict[str, Optional[int]]:
    """The UAC policy values from HKLM; None for one that is absent or unreadable."""
    out: Dict[str, Optional[int]] = {
        "EnableLUA": None,
        "ConsentPromptBehaviorAdmin": None,
        "TypeOfAdminApprovalMode": None,
    }
    try:
        import winreg
        with winreg.OpenKey(
            winreg.HKEY_LOCAL_MACHINE, _UAC_POLICY_KEY,
            0, winreg.KEY_READ | winreg.KEY_WOW64_64KEY,
        ) as key:
            for name in out:
                try:
                    value, _ = winreg.QueryValueEx(key, name)
                    out[name] = int(value)
                except (OSError, TypeError, ValueError):
                    pass
    except Exception:  # noqa: BLE001 - unreadable policy is judged as unset
        pass
    return out


def _win_token_elevation_type() -> Optional[int]:
    """This process's TokenElevationType: 1 default, 2 full, 3 limited.

    None when it cannot be read; the caller then assumes an administrator.
    """
    try:
        import ctypes
        from ctypes import wintypes
        advapi32 = ctypes.WinDLL("advapi32", use_last_error=True)
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel32.GetCurrentProcess.restype = wintypes.HANDLE
        kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
        advapi32.OpenProcessToken.argtypes = [
            wintypes.HANDLE, wintypes.DWORD, ctypes.POINTER(wintypes.HANDLE)]
        advapi32.OpenProcessToken.restype = wintypes.BOOL
        advapi32.GetTokenInformation.argtypes = [
            wintypes.HANDLE, ctypes.c_int, ctypes.c_void_p,
            wintypes.DWORD, ctypes.POINTER(wintypes.DWORD)]
        advapi32.GetTokenInformation.restype = wintypes.BOOL
        token = wintypes.HANDLE()
        if not advapi32.OpenProcessToken(
                kernel32.GetCurrentProcess(), 0x0008, ctypes.byref(token)):  # TOKEN_QUERY
            return None
        try:
            value = wintypes.DWORD(0)
            size = wintypes.DWORD(0)
            if not advapi32.GetTokenInformation(
                    token, 18, ctypes.byref(value),  # TokenElevationType
                    ctypes.sizeof(value), ctypes.byref(size)):
                return None
            return int(value.value)
        finally:
            kernel32.CloseHandle(token)
    except Exception:  # noqa: BLE001
        return None


def _readable(path: str) -> bool:
    try:
        with open(path, "rb"):
            return True
    except OSError:
        return False


def _modifiable(path: str) -> bool:
    """True when this process can rewrite `path` or add a file beside it."""
    try:
        fd = os.open(path, os.O_RDWR)       # existing file; nothing is truncated
    except OSError:
        pass
    else:
        os.close(fd)
        return True
    probe = os.path.join(os.path.dirname(path), f".ziya-gate-probe-{os.getpid()}")
    try:
        fd = os.open(probe, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
    except OSError:
        return False
    os.close(fd)
    try:
        os.unlink(probe)
    except OSError:
        pass
    return True


_UAC_REMEDY = (
    "Set User Account Control to \"Always notify\" (Control Panel > User "
    "Accounts > Change User Account Control settings), turn on Administrator "
    "protection, or run Ziya from a standard (non-administrator) account"
)


def windows_uac_policy_status() -> Tuple[bool, str]:
    """(ok, reason): does an administrator's elevation ask a human every time?"""
    policy = _win_uac_policy()
    if policy["EnableLUA"] == 0:
        return False, ("User Account Control is turned off, so every process "
                       "of an administrator is already elevated. " + _UAC_REMEDY)
    if policy["TypeOfAdminApprovalMode"] == 2:      # Administrator protection
        return True, ""
    behavior = policy["ConsentPromptBehaviorAdmin"]
    if behavior in (1, 2):      # credentials / consent, on the secure desktop
        return True, ""
    if behavior == 0:
        what = "User Account Control elevates without prompting"
    elif behavior in (3, 4):
        what = "User Account Control prompts off the secure desktop"
    else:                       # 5, the default, also when the value is unset
        what = ("User Account Control is at its default level, which elevates "
                "Windows' own programs without asking")
    return False, (f"{what}, so an unelevated process can become elevated "
                   f"with no human in the loop. {_UAC_REMEDY}")


def windows_gate_status() -> Tuple[bool, str]:
    """(ok, reason): can signed approvals be honored on this Windows machine?

    Judged from the calling process, which must be the one that verifies (the
    server or its shell subprocess), never the elevated signer: reading the
    signing key is the signer's job and here it is the failure.
    """
    if _readable(_default_private_key_path()):
        return False, (
            "the approval signing key is readable by this process: Ziya is "
            "running elevated (\"Run as administrator\"), User Account Control "
            "is off, or the key's permissions were widened. Start Ziya from a "
            "normal, unelevated session")
    if _modifiable(_default_public_key_path()):
        return False, (
            "the approval public key, or its folder, is writable by this "
            "process, so it cannot be trusted. Re-run "
            f"'{approve_command('--provision')}'")
    if _win_token_elevation_type() == _TOKEN_ELEVATION_DEFAULT:
        return True, ""         # standard user: nothing to elevate into
    return windows_uac_policy_status()


def anchor_block_reason(path: Optional[str] = None) -> str:
    """Why no signature is honored against the public key at `path`
    (default: public_key_path()); "" when signatures are judged normally.

    Only the built-in Windows location is gated.  A path named by
    ZIYA_APPROVE_PUBKEY in the server's own environment, or passed by a
    caller, is the operator's choice of anchor, exactly as on POSIX.
    """
    if not _is_windows():
        return ""
    path = path or public_key_path()
    default = _default_public_key_path()
    if os.path.normcase(os.path.abspath(path)) != os.path.normcase(os.path.abspath(default)):
        return ""
    ok, reason = windows_gate_status()
    return "" if ok else reason


def _load_public_key(path: Optional[str] = None):
    """Load the Ed25519 public verification key, tolerant of common formats.

    Returns None if the key is absent or unparseable -> caller fails closed.
    """
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey
    from cryptography.hazmat.primitives.serialization import (
        load_pem_public_key,
        load_ssh_public_key,
    )

    path = path or public_key_path()
    if anchor_block_reason(path):
        return None
    p = Path(path)
    if not p.exists():
        return None
    data = p.read_bytes()

    for loader in (load_ssh_public_key, load_pem_public_key):
        try:
            key = loader(data)
            if isinstance(key, Ed25519PublicKey):
                return key
        except Exception:
            pass

    # Raw 32-byte key, optionally base64-wrapped.
    try:
        raw = base64.b64decode(data.strip(), validate=True)
        if len(raw) == 32:
            return Ed25519PublicKey.from_public_bytes(raw)
    except Exception:
        pass
    if len(data) == 32:
        return Ed25519PublicKey.from_public_bytes(data)
    return None


def _load_ephemeral_public_key(pubkey_b64: Optional[str]):
    """Load an Ed25519 public key from a base64 raw-32-byte string.

    Used to verify ``cli-ephemeral`` session grants against the per-process key
    the manager injects at spawn. Returns None on any parse failure -> caller
    fails closed. Deliberately narrow (no file/PEM/SSH forms): the ephemeral
    pubkey only ever travels as base64 raw bytes in one env var.
    """
    if not pubkey_b64:
        return None
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey
    try:
        raw = base64.b64decode(pubkey_b64.strip(), validate=True)
    except Exception:
        return None
    if len(raw) != 32:
        return None
    return Ed25519PublicKey.from_public_bytes(raw)


def _verify_exact(delta: Dict[str, Any], sig_b64: str,
                  public_key_path: Optional[str] = None) -> bool:
    """True iff `sig_b64` is a valid root signature over exactly `delta`."""
    from cryptography.exceptions import InvalidSignature

    key = _load_public_key(public_key_path)
    if key is None:
        return False
    try:
        sig = base64.b64decode(sig_b64)
    except Exception:
        return False
    try:
        key.verify(sig, canonical(delta))
        return True
    except InvalidSignature:
        return False
    except Exception:
        return False


# ── Narrowed (bundled) signatures ────────────────────────────────────────────
# Removing part of a signed escalation (dropping one signed command) leaves a
# delta that is a strict subset of what root approved: less privilege, yet a
# plain signature no longer verifies because it is over the exact delta.  A
# bundled signature carries the signed delta beside the signature:
#
#     v2.<base64 canonical(signed_delta)>.<base64 signature>
#
# and authorizes any delta that is a subset of the signed one.  It is only
# ever made by repackaging a signature that already verifies
# (rebind_signature); nothing new is signed, and a forged bundle fails because
# the signature must still verify over the bundled delta with the root key.
# ziya-approve keeps writing plain signatures over the exact delta.  The base64
# alphabet has no '.', so a plain signature can never look like a bundle.
_BUNDLE_PREFIX = "v2."


def _is_wellformed_delta(d: Any) -> bool:
    """A non-empty delta of the shape compute_delta produces."""
    if not isinstance(d, dict) or not d:
        return False
    for k, v in d.items():
        if k == "YOLO_MODE":
            if v is not True:
                return False
        elif k in _LIST_FIELDS:
            if not isinstance(v, list) or not v or not all(isinstance(x, str) for x in v):
                return False
        else:
            return False
    return True


def delta_is_subset(delta: Dict[str, Any], signed: Dict[str, Any]) -> bool:
    """True iff every privilege in `delta` is also in `signed`."""
    for k, v in delta.items():
        if k == "YOLO_MODE":
            if v and signed.get("YOLO_MODE") is not True:
                return False
        elif not set(v or []) <= set(signed.get(k) or []):
            return False
    return True


def bundle_signature(signed_delta: Dict[str, Any], sig_b64: str) -> str:
    """Package a signature with the delta it was made over."""
    enc = base64.b64encode(canonical(signed_delta)).decode("ascii")
    return f"{_BUNDLE_PREFIX}{enc}.{sig_b64}"


def _unbundle_signature(value: Any):
    """``(signed_delta, sig_b64)`` for a well-formed bundle, else None."""
    if not isinstance(value, str) or not value.startswith(_BUNDLE_PREFIX):
        return None
    try:
        enc, raw = value[len(_BUNDLE_PREFIX):].split(".", 1)
        signed = json.loads(base64.b64decode(enc, validate=True))
    except Exception:
        return None
    if not raw or not _is_wellformed_delta(signed):
        return None
    return signed, raw


def verify_delta_signature(
    delta: Dict[str, Any],
    sig_b64: Optional[str],
    public_key_path: Optional[str] = None,
) -> bool:
    """True iff `sig_b64` authorizes `delta`.

    A plain signature must be a valid root signature over exactly `delta`; a
    bundled one must be a valid root signature over its bundled delta, of
    which `delta` is a subset.  Empty delta -> True (nothing to authorize).
    Missing key/sig, a malformed bundle, or any verification failure -> False
    (fail closed).
    """
    if not delta:
        return True
    if not sig_b64:
        return False
    if sig_b64.startswith(_BUNDLE_PREFIX):
        bundled = _unbundle_signature(sig_b64)
        if bundled is None:
            return False
        signed, raw = bundled
        return delta_is_subset(delta, signed) and _verify_exact(signed, raw, public_key_path)
    return _verify_exact(delta, sig_b64, public_key_path)


def rebind_signature(sig_value: Optional[str], prior_delta: Dict[str, Any],
                     new_delta: Dict[str, Any],
                     public_key_path: Optional[str] = None) -> Optional[str]:
    """The signature value that authorizes `new_delta`, derived from
    `sig_value` (which accompanied an env whose delta was `prior_delta`), or
    None when there is none.

    - empty `new_delta`: None (nothing to authorize; a stale signature goes).
    - `new_delta == prior_delta`: `sig_value` unchanged, not re-verified, so
      an edit that leaves the escalation alone never changes signature state.
    - `new_delta` equal to what the signature verifiably covers: the plain
      signature; a strict subset of it: a bundled signature.
    - anything else (wider or different delta, invalid signature): None.

    Never signs anything and never raises.
    """
    if not new_delta or not sig_value:
        return None
    if new_delta == prior_delta:
        return sig_value
    try:
        if sig_value.startswith(_BUNDLE_PREFIX):
            bundled = _unbundle_signature(sig_value)
            if bundled is None:
                return None
            signed, raw = bundled
        else:
            signed, raw = prior_delta, sig_value
        if not signed or not delta_is_subset(new_delta, signed):
            return None
        if not _verify_exact(signed, raw, public_key_path):
            return None
        return raw if new_delta == signed else bundle_signature(signed, raw)
    except Exception:
        return None


# ── CLI-task (tasks.yaml) escalation hashing ──────────────────────────────────
# CLI tasks (``ziya task <name>``) escalate via an ``allow`` block with a
# different shape than a card scope: ``commands`` / ``git_operations`` /
# ``write_patterns`` (see app/task_runner.py). They authorize through the same
# signed approval store and chokepoint as cards (design §6), but the privilege
# hash is projected over the ``allow`` fields rather than the card scope's
# shell_commands + writable paths. Same canonical() encoding, so the sign and
# verify halves cannot drift.

_CLI_ALLOW_FIELDS = ("commands", "git_operations", "write_patterns")


def cli_escalation_block(allow: Any) -> Dict[str, Any]:
    """Extract the privilege-bearing fields from a CLI task ``allow`` mapping.

    Returns {} when the allow block grants no escalation — the signal that no
    approval is required (the task runs at the floor regardless). Entries are
    de-duplicated and sorted so the canonical form is order-independent.
    """
    if not allow or not isinstance(allow, dict):
        return {}
    block: Dict[str, Any] = {}
    for field in _CLI_ALLOW_FIELDS:
        vals = sorted({
            str(x).strip() for x in (allow.get(field) or []) if str(x).strip()
        })
        if vals:
            block[field] = vals
    return block


def cli_task_hash(allow: Any) -> str:
    """SHA-256 over the canonical CLI escalation block. "" when no escalation."""
    block = cli_escalation_block(allow)
    if not block:
        return ""
    import hashlib
    return hashlib.sha256(canonical(block)).hexdigest()


def is_env_scope_authorized(
    env: Dict[str, str], public_key_path: Optional[str] = None
) -> bool:
    """Top-level verifier the shell subprocess calls at init.

    True  -> the env's escalations (if any) are approved; honor them as-is.
    False -> escalation present but unauthorized; caller must fall to floor.

    An escalation delta is honored if it is backed by EITHER:
      (1) a durable env-scope signature (ZIYA_SCOPE_SIG, root-minted by
          ``ziya-approve``) — permanent until the config changes; or
      (2) a valid session grant (ZIYA_SESSION_GRANT bound to the current
          ZIYA_SESSION_NONCE) — the ephemeral runtime-consent tier, alive only
          for this server start and re-applied to the subprocess via a shell
          restart. The default provider's trust anchor is the same root key,
          so an ephemeral grant is "lighter artifact, same proof"; alternate
          providers (biometric / remote re-auth) verify against their own
          anchor keyed off the grant's ``provider`` field.
    Either path failing closed -> the caller clamps to the floor.
    """
    scope = parse_env_scope(env)
    delta = compute_delta(scope)
    if not delta:
        return True
    if verify_delta_signature(delta, env.get(SIG_ENV_KEY, ""), public_key_path):
        return True
    return verify_session_grant(
        delta,
        env.get(SESSION_GRANT_ENV_KEY, ""),
        env.get(SESSION_NONCE_ENV_KEY, ""),
        public_key_path,
        env.get(EPHEMERAL_PUBKEY_ENV_KEY, ""),
    )


def strip_escalations(env: Dict[str, str]) -> Dict[str, str]:
    """Return a copy of `env` with privilege-bearing fields clamped to the floor.

    Used when verification fails. Preserves *narrowing* (keeps requested entries
    that are within the floor) while dropping every entry beyond it; forces YOLO
    off and removes the signature var. Downstream merge logic then lands on the
    floor for the dropped escalations.
    """
    floor = _floor()
    scope = parse_env_scope(env)
    out = dict(env)
    for key in _LIST_FIELDS:
        if key in scope:
            kept = [v for v in scope[key] if v in floor[key]]
            out[key] = ",".join(kept)
    out["YOLO_MODE"] = "false"
    out.pop(SIG_ENV_KEY, None)
    return out


# ── Signing side (root-invoked ``ziya-approve`` only) ─────────────────────────
# These live here, beside verify_delta_signature, so the sign and verify halves
# share one canonical() definition and cannot drift. Co-location leaks nothing:
# security rests on the private-key file's root:root 0600 permissions, NOT on
# code secrecy — the agent can import this module but cannot read the key.

def load_private_key(path: Optional[str] = None):
    """Load the Ed25519 signing key. Raises on permission / format error.

    Accepts PKCS8/PEM (what the provisioning script writes) and OpenSSH private
    formats. Resolves the path at call time (private_key_path()) when not given.
    """
    from cryptography.hazmat.primitives.serialization import (
        load_pem_private_key,
        load_ssh_private_key,
    )
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

    data = Path(path or private_key_path()).read_bytes()
    last_err: Optional[Exception] = None
    for loader in (load_pem_private_key, load_ssh_private_key):
        try:
            key = loader(data, password=None)
            if isinstance(key, Ed25519PrivateKey):
                return key
        except Exception as e:  # noqa: BLE001 — try next format
            last_err = e
    raise ValueError(f"not a usable Ed25519 private key: {last_err}")


def sign_delta(delta: Dict[str, Any], private_key=None) -> str:
    """Return the base64 Ed25519 signature over the canonical delta.

    The produced string is exactly what verify_delta_signature() checks and what
    travels to the subprocess as ZIYA_SCOPE_SIG. An empty delta is a no-op
    (returns "") — nothing to authorize, no signature needed.
    """
    if not delta:
        return ""
    key = private_key if private_key is not None else load_private_key()
    return base64.b64encode(key.sign(canonical(delta))).decode("ascii")


# ── Ephemeral session-grant primitives (runtime consent tier) ─────────────────
# A session grant authorizes an escalation delta for the lifetime of ONE server
# start only. It is the ephemeral sibling of the durable env-scope signature
# (verify_delta_signature): same canonical() encoding and same trust anchor
# (the root key, for the default `os-credential` provider), but bound to a
# per-server-start NONCE so it dies automatically on the next server restart —
# no on-disk lifecycle to expire. The `provider` field records which trust
# anchor minted it (future: biometric / remote-reauth verify against a
# different key; `bypass` is an explicit, root-config-gated owned risk).
#
# Binding rules enforced at verify time (all must hold):
#   1. record.nonce  == the current server-start nonce  (ephemerality)
#   2. record.scope_hash == sha256(canonical(delta))    (binds to exact delta)
#   3. signature verifies over the canonical record message (unforgeable)
# Any miss -> not authorized -> caller falls back to the floor (fail-closed).

_SESSION_GRANT_FIELDS = ("nonce", "scope_hash", "provider", "granted_by", "granted_at")


def session_grant_scope_hash(delta: Dict[str, Any]) -> str:
    """SHA-256 over the canonical escalation delta. "" when the delta is empty."""
    if not delta:
        return ""
    import hashlib
    return hashlib.sha256(canonical(delta)).hexdigest()


def _session_grant_message(nonce: str, scope_hash: str, provider: str,
                           granted_by: str, granted_at: int) -> bytes:
    """Canonical bytes signed/verified for a session-grant record."""
    return canonical({
        "nonce": nonce,
        "scope_hash": scope_hash,
        "provider": provider,
        "granted_by": granted_by,
        "granted_at": granted_at,
    })


def sign_session_grant(nonce: str, delta: Dict[str, Any], provider: str,
                       granted_by: str, granted_at: int,
                       private_key=None) -> Dict[str, Any]:
    """Mint a signed session-grant record for `delta`, bound to `nonce`.

    Returns the full record (including the base64 signature) ready to be
    serialized into ZIYA_SESSION_GRANT. Empty delta -> ValueError (nothing to
    grant; callers should never mint a grant for a non-escalation).
    Only the root-invoked signer holds the private key for the default
    `os-credential` provider.
    """
    if not delta:
        raise ValueError("refusing to mint a session grant for an empty delta")
    scope_hash = session_grant_scope_hash(delta)
    key = private_key if private_key is not None else load_private_key()
    msg = _session_grant_message(nonce, scope_hash, provider, granted_by, granted_at)
    sig = base64.b64encode(key.sign(msg)).decode("ascii")
    return {
        "nonce": nonce,
        "scope_hash": scope_hash,
        "delta": delta,
        "provider": provider,
        "granted_by": granted_by,
        "granted_at": granted_at,
        "signature": sig,
    }


def verify_session_grant(delta: Dict[str, Any], grant_json: Optional[str],
                         current_nonce: Optional[str],
                         public_key_path: Optional[str] = None,
                         ephemeral_pubkey_b64: Optional[str] = None) -> bool:
    """True iff `grant_json` is a valid session grant for `delta` this session.

    Empty delta -> True (nothing to authorize). Otherwise ALL must hold:
    parseable record, nonce matches `current_nonce`, scope_hash matches the
    delta, and the signature verifies against the trusted key. Any failure or
    a blank nonce -> False (fail-closed). The default provider's trust anchor
    is the root public key. The ``cli-ephemeral`` provider instead verifies
    against ``ephemeral_pubkey_b64`` (the manager's per-process key), so a grant
    minted in-process by the interactive CLI is honored without the root key,
    while a stale (wrong nonce) or forged (wrong key) grant still fails closed.
    """
    if not delta:
        return True
    if not grant_json or not current_nonce:
        return False
    from cryptography.exceptions import InvalidSignature
    try:
        record = json.loads(grant_json)
        nonce = record["nonce"]
        scope_hash = record["scope_hash"]
        provider = record["provider"]
        granted_by = record["granted_by"]
        granted_at = int(record["granted_at"])
        sig_b64 = record["signature"]
    except (TypeError, ValueError, KeyError, json.JSONDecodeError):
        return False
    if nonce != current_nonce:
        return False
    if scope_hash != session_grant_scope_hash(delta):
        return False
    if provider == EPHEMERAL_PROVIDER:
        key = _load_ephemeral_public_key(ephemeral_pubkey_b64)
    else:
        key = _load_public_key(public_key_path)
    if key is None:
        return False
    msg = _session_grant_message(nonce, scope_hash, provider, granted_by, granted_at)
    try:
        key.verify(base64.b64decode(sig_b64), msg)
        return True
    except InvalidSignature:
        return False
    except Exception:
        return False


# ── Task-scope authorization (ASR F-001, design doc §4.1/§4.2) ────────────────
# Card/CLI task escalations (shell_commands + writable paths) are authorized by
# a SEPARATE signed approval-record store keyed by (task_id, scope_hash), not by
# a field embedded on the card — so task-definition files stay plain and
# hand-editable, approvals are portable, the gate is disable-able by clearing the
# store, and there is one signed audit ledger of all authorized escalations.
# The privilege-bearing fields are shell_commands and writable paths ONLY;
# tools/skills are restrictions (allowlists that narrow capability, not
# escalations) and readable paths are advisory (F-006), so neither is hashed —
# editing them must not churn an approval.

def _task_shell_floor() -> set:
    """Shell commands that a ``shell_commands`` grant would NOT escalate.

    A grant only matters for a command the base allowlist does not already
    permit outright (see shell_server.is_command_allowed's per-segment
    no-match consultation of the grant). So a command already in the base
    allowlist that carries no *further* runtime gate is a no-op grant and
    must not be reported as an escalation.

    Destructive commands, interpreters, and in-place-edit tools stay OUT of
    the floor even though they're in the allowlist: a ``shell_commands``
    grant bypasses their write-policy / destructive checks (Slice B), so
    granting them genuinely escalates. Subtracting them here would silently
    drop a real escalation — a security regression.

    Plugin-independent (base config sources only), for the same reason
    ``_floor()`` is: the out-of-process signer and the plugin-loaded status
    API must compute the identical floor or signatures/hashes diverge.
    """
    from app.config.shell_config import get_base_shell_config
    from app.config.write_policy import DEFAULT_WRITE_POLICY

    allow = set(get_base_shell_config().get("allowedCommands", []))
    gated = set(DEFAULT_WRITE_POLICY.get("destructive_commands", []))
    gated |= set(DEFAULT_WRITE_POLICY.get("allowed_interpreters", []))
    gated |= set(DEFAULT_WRITE_POLICY.get("inplace_edit_flags", {}).keys())
    return allow - gated


def _task_safe_write_floor() -> list:
    """The default safe-write paths a writable grant would NOT escalate."""
    from app.config.write_policy import DEFAULT_WRITE_POLICY
    return list(DEFAULT_WRITE_POLICY.get("safe_write_paths", []))


def _path_within_floor(path: str, safe_paths: list) -> bool:
    """True iff ``path`` is contained in one of the floor safe-write paths.

    Mirrors WritePolicyManager._check_path's containment (normpath + os.sep
    boundary) so a writable grant the base policy already permits (e.g.
    ``.ziya/audit`` inside ``.ziya/``) is not reported as an escalation.
    """
    norm = os.path.normpath(path)
    for safe in safe_paths:
        s = os.path.normpath(safe.rstrip("/")) if safe.rstrip("/") else safe
        if norm == s or norm.startswith(s + os.sep):
            return True
    return False


def task_escalation_block(*scopes: Any) -> Dict[str, Any]:
    """Extract the privilege-bearing fields from one or more TaskScope-like
    objects, unioned.

    Callers pass the FULL effective hierarchy — deck scope, card scope,
    every ancestor block's scope, and the target block's own scope — so
    the escalation reported/signed/hashed matches exactly what
    ``app.agents.block_executor.ExecutionContext.effective_scope`` grants
    at run time.  A single scope still works (backward compatible).
    ``None`` entries are skipped.

    Returns {} when the union grants no escalation (no shell_commands, no
    writable paths anywhere in the chain) — an empty block means "no
    approval needed; runs at floor".  Grants already covered by the default
    floor are subtracted first (a shell command in the base allowlist, or a
    writable path inside a default safe-write path like ``.ziya/``), so a card
    requesting only floor-covered permissions needs no signature — parity with
    ``compute_delta`` for the env-scope path.
    Duck-typed (getattr) so it works on the pydantic TaskScope without importing
    the model here (keeps this module dependency-light and import-cycle-free) —
    and, just as importantly, works on the SimpleNamespace-wrapped scopes the
    out-of-process signer and compliance audit build without pydantic.
    """
    shell_floor = _task_shell_floor()
    safe_paths = _task_safe_write_floor()
    shell_cmds: set = set()
    writable: set = set()
    for scope in scopes:
        if scope is None:
            continue
        for c in (getattr(scope, "shell_commands", []) or []):
            if c not in shell_floor:
                shell_cmds.add(c)
        for e in (getattr(scope, "paths", []) or []):
            path = getattr(e, "path", None)
            if (path and getattr(e, "write", False)
                    and not _path_within_floor(path, safe_paths)):
                writable.add(path)
    block: Dict[str, Any] = {}
    if shell_cmds:
        block["shell_commands"] = sorted(shell_cmds)
    if writable:
        block["writable_paths"] = sorted(writable)
    return block


def task_scope_hash(*scopes: Any) -> str:
    """SHA-256 over the canonical task escalation block for one or more
    scope layers (see ``task_escalation_block``). "" when no escalation."""
    block = task_escalation_block(*scopes)
    if not block:
        return ""
    import hashlib
    return hashlib.sha256(canonical(block)).hexdigest()


def _approval_record_message(task_id: str, scope_hash: str,
                             approved_by: str, approved_at: int,
                             expires_at: Optional[int] = None) -> bytes:
    """Canonical bytes signed/verified for an approval record.

    ``expires_at`` is folded into the signed payload ONLY when present, so
    records minted before expiry existed (no ``expires_at`` field) reconstruct
    byte-identical bytes and still verify. Because the field is inside the
    signed message, a tamperer cannot add, strip, or extend an expiry without
    invalidating the signature.
    """
    payload: Dict[str, Any] = {
        "task_id": task_id,
        "scope_hash": scope_hash,
        "approved_by": approved_by,
        "approved_at": approved_at,
    }
    if expires_at is not None:
        payload["expires_at"] = int(expires_at)
    return canonical(payload)


def sign_approval_record(task_id: str, scope_hash: str, approved_by: str,
                         approved_at: int, private_key=None,
                         expires_at: Optional[int] = None) -> str:
    """Return the base64 Ed25519 signature over an approval record."""
    key = private_key if private_key is not None else load_private_key()
    msg = _approval_record_message(task_id, scope_hash, approved_by,
                                   approved_at, expires_at)
    return base64.b64encode(key.sign(msg)).decode("ascii")


def verify_approval_record(record: Dict[str, Any],
                           public_key_path: Optional[str] = None) -> bool:
    """True iff record's signature is a valid root signature over its fields.

    Fail-closed: missing fields, missing key, or any verification error -> False.
    The caller must SEPARATELY check that record['scope_hash'] matches the
    task's CURRENT scope hash (a valid record for an old hash must not authorize
    a widened scope — that check lives in scope_approvals.is_scope_authorized).

    If the record carries a signed ``expires_at``, it is enforced here: an
    otherwise-valid signature whose expiry is in the past -> False.
    """
    from cryptography.exceptions import InvalidSignature
    exp = record.get("expires_at")
    try:
        sig_b64 = record["signature"]
        msg = _approval_record_message(
            record["task_id"], record["scope_hash"],
            record["approved_by"], int(record["approved_at"]),
            int(exp) if exp is not None else None,
        )
    except (KeyError, TypeError, ValueError):
        return False
    key = _load_public_key(public_key_path)
    if key is None:
        return False
    try:
        key.verify(base64.b64decode(sig_b64), msg)
    except InvalidSignature:
        return False
    except Exception:
        return False
    # Signature is valid — now enforce the signed expiry (fail-closed).
    if exp is not None:
        import time
        if time.time() > int(exp):
            return False
    return True