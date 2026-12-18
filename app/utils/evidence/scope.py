"""Ledger scope tokens (design/evidence-ledger.md, Write paths and Security).

A shell command run through the shell MCP server receives two environment
variables, ``ZIYA_LEDGER_URL`` and ``ZIYA_LEDGER_SCOPE``, so a script can
record observations and claims by POSTing to the running server.  The scope
token is the provenance the server will stamp on those records: the project
root (which ledger), and the conversation, run, block and attempt the
command was issued from.  The script never supplies provenance itself.

The token is ``base64url(payload JSON) . HMAC-SHA256(payload)`` under the
per-user ledger key, with an expiry.  A leaked token lets its holder append
records attributed to that block until it expires, and nothing else: it is
accepted only by the localhost ledger routes.
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import json
import os
import re
import time
from typing import Any, Dict, Optional, Tuple

from .store import canonical_json, signing_key

ENV_URL = "ZIYA_LEDGER_URL"
ENV_SCOPE = "ZIYA_LEDGER_SCOPE"
HEADER = "X-Ziya-Ledger-Scope"

# A shell command may be a long analysis; a token expiring mid-run would
# turn a successful script into a 401 at its last step.
DEFAULT_TTL_S = 4 * 3600

_PROVENANCE_KEYS = ("conversation_id", "run_id", "block_id", "iteration", "source", "job_id")

# The dataset interface for spawned processes (design/dataset-reuse.md §11)
# shares this token.  A job's token names its job and lives as long as the
# job may run plus this grace; the dataset routes refuse it once the job has
# been gone this long.
ENV_DATASET_URL = "ZIYA_DATASET_URL"
JOB_TOKEN_GRACE_S = 600.0


def issue(project_root: str, provenance: Optional[Dict[str, Any]] = None,
          ttl_s: float = DEFAULT_TTL_S, namespace: Optional[str] = None,
          job_root: Optional[str] = None) -> str:
    """``namespace`` is the inherited default namespace for claims recorded
    with this token (a State block's ``evidence_namespace``).  ``job_root``
    (with ``provenance["job_id"]``) is the project root the job's record lives
    under, which inside a card with a scope ``cwd`` is not ``project_root``."""
    payload = {"project_root": str(project_root), "exp": time.time() + ttl_s}
    for k in _PROVENANCE_KEYS:
        v = (provenance or {}).get(k)
        if v not in (None, ""):
            payload[k] = v
    if namespace:
        payload["namespace"] = namespace
    if job_root and payload.get("job_id"):
        payload["job_root"] = str(job_root)
    body = canonical_json(payload)
    sig = hmac.new(signing_key(), body, hashlib.sha256).hexdigest()
    return base64.urlsafe_b64encode(body).decode().rstrip("=") + "." + sig


def verify(token: Optional[str]) -> Optional[Dict[str, Any]]:
    """The token's payload if its signature verifies and it has not expired."""
    if not token or "." not in token:
        return None
    b64, _, sig = token.rpartition(".")
    try:
        body = base64.urlsafe_b64decode(b64 + "=" * (-len(b64) % 4))
        payload = json.loads(body)
    except (ValueError, TypeError):
        return None
    if not isinstance(payload, dict) or not payload.get("project_root"):
        return None
    want = hmac.new(signing_key(), canonical_json(payload), hashlib.sha256).hexdigest()
    if not hmac.compare_digest(sig, want):
        return None
    if float(payload.get("exp", 0)) < time.time():
        return None
    return payload


def provenance_from_scope(payload: Dict[str, Any]) -> Dict[str, Any]:
    """The provenance stamped on records written with this token."""
    out = {"via": "shell"}
    out.update({k: payload[k] for k in _PROVENANCE_KEYS if k in payload})
    return out


ENV_CACHE_DIR = "ZIYA_CACHE_DIR"
ENV_CACHE_OWNER = "ZIYA_CACHE_OWNER"
_OWNER_ID_SAFE = re.compile(r"[^A-Za-z0-9._-]")


def cache_owner(provenance: Optional[Dict[str, Any]]) -> Tuple[str, str]:
    """``(owner, owner_path)`` for a call's provenance (spec §6.2).

    A Task Card run owns its tasks' scratch (``run:<id>`` → ``run/<id>``),
    else the conversation (``conv:<id>`` → ``conv/<id>``), else ``adhoc``.
    Ids are reduced to a filename-safe alphabet for the path.
    """
    prov = provenance or {}
    for key, kind in (("run_id", "run"), ("conversation_id", "conv")):
        v = prov.get(key)
        if v not in (None, ""):
            safe = _OWNER_ID_SAFE.sub("_", str(v))[:128] or "_"
            if safe in (".", ".."):
                safe = "_"
            return f"{kind}:{v}", f"{kind}/{safe}"
    return "adhoc", "adhoc"


def cache_envelope(project_root: Optional[str], conversation_id: Optional[str] = None,
                   provenance: Optional[Dict[str, Any]] = None) -> Optional[Dict[str, str]]:
    """``{cache_dir, cache_owner}`` for a project and the current call.
    Pure: the directory is not created (``ensure_cache_dir`` does that)."""
    try:
        if not project_root:
            return None
        if provenance is None:
            from .service import task_context
            provenance = task_context(conversation_id)
        owner, owner_path = cache_owner(provenance)
        # Inside a Task block with a scope ``cwd`` the caller's root is that
        # subdirectory; the cache keys on the card's root, as the ledger and
        # datasets do, so one run has one cache (task_executor grants it).
        from .service import ledger_root
        root = os.path.join(os.path.realpath(str(ledger_root(str(project_root)) or project_root)),
                            ".ziya", "cache")
        return {"cache_dir": os.path.join(root, *owner_path.split("/")), "cache_owner": owner}
    except Exception:  # noqa: BLE001 -- never blocks a command
        return None


def ensure_cache_dir(path: str) -> None:
    """Create a cache directory (and ``.ziya/cache``) mode 0700, lazily, at spawn."""
    os.makedirs(path, mode=0o700, exist_ok=True)
    try:
        os.chmod(path, 0o700)
    except OSError:
        pass


def build_envelope(project_root: Optional[str],
                   conversation_id: Optional[str] = None) -> Optional[Dict[str, str]]:
    """``{url, token, cache_dir, cache_owner}`` for the shell server to hand
    to child processes.

    Provenance comes from the server's own context: the conversation id the
    caller passed, and the task run/block ids from the usage-attribution
    contextvar the task executor sets.  Never raises: a failure here must
    not block a shell command, it just leaves the variables unset.
    """
    if not project_root:
        return None
    prov: Optional[Dict[str, Any]] = None
    try:
        from .service import task_context
        prov = task_context(conversation_id)
    except Exception:  # noqa: BLE001 -- see docstring
        prov = None
    # The cache keys do not depend on the ledger token: compute them outside
    # the guard around issue() so a token failure (no signing key) still
    # hands the shell child its cache dir, as policy.child_env does for jobs.
    out: Dict[str, str] = dict(
        cache_envelope(project_root, conversation_id, provenance=prov) or {})
    try:
        from app.config.env_registry import ziya_env
        try:
            port = int(ziya_env("ZIYA_PORT") or 6969)
        except (TypeError, ValueError):
            port = 6969
        from .service import default_namespace, ledger_root
        token = issue(ledger_root(project_root), prov or {},
                      namespace=default_namespace())
        out.update({"url": f"http://127.0.0.1:{port}/api/ledger", "token": token,
                    "dataset_url": dataset_url(port)})
    except Exception:  # noqa: BLE001 -- see docstring
        pass
    return out or None


def dataset_url(port: Optional[int] = None) -> str:
    """``$ZIYA_DATASET_URL`` for a process this server spawns."""
    if port is None:
        try:
            from app.config.env_registry import ziya_env
            port = int(ziya_env("ZIYA_PORT") or 6969)
        except (TypeError, ValueError, ImportError):
            port = 6969
    return f"http://127.0.0.1:{int(port)}/api/datasets/v1"


def build_job_envelope(project_root: Optional[str], conversation_id: Optional[str], *,
                       job_id: str, max_runtime_s: float) -> Optional[Dict[str, str]]:
    """``build_envelope`` for a job: the token names the job and is valid for
    the job's runtime limit plus ``JOB_TOKEN_GRACE_S`` (a job may run 24 h; the
    shell tool's 4 h token would turn its last write into a 401).  Never raises."""
    out = build_envelope(project_root, conversation_id)
    if not out or not project_root:
        return out
    try:
        from .service import default_namespace, ledger_root, task_context
        prov = dict(task_context(conversation_id) or {}, job_id=job_id)
        out["token"] = issue(ledger_root(project_root), prov,
                             ttl_s=float(max_runtime_s) + JOB_TOKEN_GRACE_S,
                             namespace=default_namespace(), job_root=project_root)
    except Exception:  # noqa: BLE001 -- keeps the shell token
        pass
    return out
