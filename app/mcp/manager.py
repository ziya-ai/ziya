"""
MCP Manager for handling multiple MCP servers and integrating with Ziya.
"""

import asyncio
import os
import sys
import re
import json
import base64
import secrets
from typing import Dict, List, Optional, Any
from pathlib import Path

from app.mcp.client import MCPClient, MCPResource, MCPTool, MCPPrompt, _detect_dependency_mismatch # Assuming MCPClient is in the same directory or sys.path is configured
from app.config.env_registry import ziya_env
from app.utils.logging_utils import logger
from app.mcp.dynamic_tools import get_dynamic_loader
from app.mcp.tool_guard import scan_tool_description, detect_shadowing, fingerprint_tools, check_fingerprint_change, classify_warnings
from app.utils import mcp_update_policy as _upd
import time

# How long get_server_status reports an update that was approved under a
# server's setting.  A held update is reported for as long as it is held.
DEFINITION_NOTICE_TTL_S = 3600
from app.context import get_project_root_or_none, get_conversation_id_or_none

# Default timeout (seconds) for individual MCP tool executions when no
# tool-specific timeout is provided.  Override via ZIYA_TOOL_TIMEOUT.
DEFAULT_TOOL_TIMEOUT = 120
# Buffer added on top of a tool's own timeout so inner layers fire first.
TOOL_TIMEOUT_BUFFER = 15


def build_task_scope_envelope() -> Optional[Dict[str, Any]]:
    """Build the shell ``_task_scope`` grant envelope from the active task
    contextvars, or None when no task grant is active (ASR F-001).

    Centralizing this makes escalation delivery path-independent: any caller
    reaching ``call_tool`` for the shell server while a task grant is active
    gets the envelope without having to construct it. Returns None when no
    writable/readable/shell grant is set, so normal non-task calls add nothing.
    Never raises — an envelope-build failure must not block dispatch.
    """
    try:
        from app.context import (
            get_task_writable_paths, get_task_readable_paths,
            get_task_shell_commands, get_task_shell_timeout,
            get_project_root,
        )
        twp = get_task_writable_paths()
        trp = get_task_readable_paths()
        tsc = get_task_shell_commands()
        tst = get_task_shell_timeout()
        if not (twp or trp or tsc or tst):
            return None
        return {
            "writable": twp or [],
            "readable": trp or [],
            "shell_commands": list(tsc) if tsc else [],
            "shell_timeout_secs": tst,
            "project_root": get_project_root() or "",
        }
    except Exception:  # noqa: BLE001 — never block dispatch on envelope build
        return None


# Best-effort mapping from a missing launcher to the thing that provides it.
# Deliberately small: a wrong-but-confident install instruction is worse than
# none, so unknown commands get a generic PATH explanation instead of a guess.
_COMMAND_PROVIDERS: Dict[str, Dict[str, str]] = {
    "npx": {"provides": "Node.js", "install": "brew install node"},
    "node": {"provides": "Node.js", "install": "brew install node"},
    "uvx": {"provides": "uv", "install": "brew install uv"},
    "uv": {"provides": "uv", "install": "brew install uv"},
    "docker": {"provides": "Docker", "install": "brew install --cask docker"},
    "bunx": {"provides": "Bun", "install": "brew install oven-sh/bun/bun"},
    "deno": {"provides": "Deno", "install": "brew install deno"},
}


def _install_hint_for_command(command: str) -> str:
    """Explain how to obtain a launcher that is missing from PATH.

    Version-manager shims (nvm, asdf, pyenv) are the common false negative:
    the binary exists in an interactive shell but not in the environment Ziya
    was launched from, so that case is called out explicitly rather than
    telling the user to install something they already have.
    """
    base = os.path.basename(command)
    known = _COMMAND_PROVIDERS.get(base)
    shim_note = (
        f" If '{base}' is installed via a version manager (nvm, asdf, pyenv), "
        f"Ziya's PATH may not include its shims — set an absolute path in "
        f"'command', or start Ziya from a login shell."
    )
    if known:
        return (
            f"'{base}' is provided by {known['provides']}. "
            f"Install it with: {known['install']}.{shim_note}"
        )
    return (
        f"Install '{base}' and make sure it is on your PATH.{shim_note}"
    )


def _resolve_bearer_token(server_name: str, auth_config: Dict[str, Any]) -> str:
    """Resolve an MCP server's bearer token, preferring env-var indirection.

    ``token_env`` keeps the secret out of mcp_config.json; an inline
    ``token`` literal sits in plaintext in that file, which is NOT covered
    by at-rest encryption (SEC-008). Inline use is honored for
    compatibility but warned about so operators can migrate to token_env.
    """
    inline = auth_config.get("token")
    if inline:
        logger.warning(
            f"🔒 MCP server '{server_name}': bearer token is set inline in the "
            f"config file (plaintext, not encrypted at rest). Prefer "
            f'"token_env" to reference an environment variable instead.'
        )
        return inline
    env_name = auth_config.get("token_env", "")
    return os.environ.get(env_name, "") if env_name else ""


class MCPManager:
    """
    Manager for MCP servers and their integration with Ziya.
    
    This class handles:
    - Loading MCP server configurations
    - Managing connections to multiple MCP servers
    - Providing unified access to MCP resources, tools, and prompts
    - Integrating MCP capabilities with Ziya's agent system
    """

    def __init__(self, config_path: Optional[str] = None):
        """
        Initialize the MCP manager.
        
        Args:
            config_path: Path to MCP configuration file
        """
        self.config_path = config_path or self._find_config_file()
        self.clients: Dict[str, MCPClient] = {}
        
        # Populated by initialize(); pre-set to {} so any access before
        # initialize() completes (e.g. a request racing the background
        # init task) sees an empty dict instead of raising AttributeError
        # [PenPal #120, CWE-476].
        self.server_configs: Dict[str, Any] = {}
        
        # Persisted enable/disable overrides that survive reinitialize.
        # Set by toggle_server, checked during initialize.
        self._server_enabled_overrides: Dict[str, bool] = {}
        
        # Per-project instance pool for workspace-scoped servers
        # Structure: {server_name: {project_path: MCPClient}}
        self.workspace_scoped_clients: Dict[str, Dict[str, MCPClient]] = {}
        self._workspace_instance_last_used: Dict[str, Dict[str, float]] = {}
        self._workspace_instance_timeout = 300  # 5 minutes
        self._last_workspace_cleanup = 0.0
        # Background reaper for idle workspace-scoped subprocesses. Started
        # lazily when the first instance is created; cancelled on shutdown.
        self._workspace_reaper_task: Optional[asyncio.Task] = None
        self._workspace_reaper_interval = 60.0
        self.config_search_paths: List[str] = []
        # Where each configured server came from (built-in, plugin, config
        # file, registry). Populated by the config loader; read by the status view.
        self.server_sources: Dict[str, Dict[str, Any]] = {}
        self.builtin_server_definitions = self._get_builtin_server_definitions()
        self.is_initialized = False
        
        # Stores a user-facing error message when the config file fails to parse
        self.config_error: Optional[str] = None
        # Per-server findings from a config that parsed but contains unusable
        # entries (typo'd keys, wrong value types). Distinct from
        # config_error, which is whole-file and fatal: these are per-entry and
        # advisory, so a file can be loadable and still report problems.
        self.config_findings: List[Dict[str, Any]] = []

        # Tool caching to eliminate redundant get_all_tools calls
        self._tools_cache: Optional[List[MCPTool]] = None
        self._tools_cache_timestamp: float = 0
        self._tools_cache_ttl: float = 300  # 5 minutes cache TTL
        self._reconnection_attempts: Dict[str, float] = {}  # Track last reconnection attempt per server
        self._failed_servers: Dict[str, float] = {}  # server_name → timestamp when marked failed
        self._failed_server_ttl: float = 300  # seconds before a failed server becomes eligible for retry
        self._reconnection_failures: Dict[str, int] = {}  # server_name → consecutive failure count
        
        # Tool definition fingerprints for rug-pull detection (ATC mitigation).
        # Loaded from disk so the human-approved baseline survives restarts —
        # otherwise a rug-pull between the last restart and this one is never
        # detected (old_fp is None on first connect, so no comparison runs).
        self._tool_fingerprints: Dict[str, str] = {}
        # Under the Ziya home (ZIYA_HOME when set), like mcp_config.json, and
        # where ziya-approve looks for the nonce and grant files.  These were
        # ~/.ziya whatever ZIYA_HOME said, so every test run and scratch
        # script that built a manager overwrote the running server's session
        # nonce (voiding `ziya-approve --session` until a restart) and its
        # fingerprint baseline.
        from app.utils.paths import get_ziya_home
        self._state_dir: Path = get_ziya_home()
        self._fingerprint_store_path = self._state_dir / "mcp_tool_fingerprints.json"
        # PenPal #131 [CWE-667]: serialize the singleton's lifecycle mutators
        # (initialize / shutdown / restart_server / the detached
        # _cleanup_stuck_external_servers background task) so concurrent
        # callers — e.g. two overlapping POST /api/mcp/initialize requests, or
        # a reinitialize racing the periodic cleanup task — cannot interleave
        # read-modify-write on self.clients / self.is_initialized (double
        # shutdown+init, or 'dict changed size during iteration' when cleanup
        # walks self.clients while shutdown() clears it). Created lazily: the
        # manager is constructed by the sync get_mcp_manager() which may run
        # before any event loop exists, and an asyncio.Lock binds to the
        # running loop at creation time.
        self._lifecycle_lock: Optional[asyncio.Lock] = None
        self._load_persisted_fingerprints()
        # Persistent, fingerprint-bound force-accept records: server_name ->
        # the exact tool fingerprint a human explicitly accepted via
        # force-reauthorization (accepting a blocking injection-pattern match).
        # A force decision therefore SURVIVES restart — the connect-time
        # poisoning scan keeps a blocking tool when the current fingerprint
        # still equals the accepted one. This is strictly narrower than
        # marking the server "trusted" (which disables scanning entirely,
        # forever): the acceptance is bound to the specific descriptions the
        # human reviewed, so if the definitions mutate again the fingerprint
        # no longer matches, the record no longer applies, and the scan
        # (and rug-pull quarantine) re-engage automatically — the override
        # self-revokes on any later change.
        self._force_accepted_fingerprints: Dict[str, str] = {}
        self._force_accept_store_path = self._state_dir / "mcp_force_accepts.json"
        self._load_persisted_force_accepts()
        # server_name -> True while quarantined pending re-authorization.
        # Quarantined servers' tools are excluded from get_all_tools()/call_tool().
        self._quarantined_servers: set = set()
        # server_name -> what this process last did about a definition change:
        # {state: held | accepted, detail, summary, reason, policy, at}.
        # Read by get_server_status for the Bench button.
        self._definition_notices: Dict[str, Dict[str, Any]] = {}

        self.tool_timeout: float = float(os.environ.get("ZIYA_TOOL_TIMEOUT", DEFAULT_TOOL_TIMEOUT))

        # Loop detection for repetitive tool calls
        self._recent_tool_calls: Dict[str, List[tuple]] = {}  # conversation_id -> [(tool_name, arguments, timestamp)]
        self._max_recent_calls = 10
        self._loop_detection_window = 60  # seconds - increased for conversation-aware tracking

        # F-010: per-turn aggregate tool-call ceiling (circuit breaker).
        # Complements the per-round (ZIYA_MAX_TOOLS_PER_ROUND) limit by bounding
        # the TOTAL tool calls within one streaming response (one user turn),
        # stopping a prompt-injection/hallucination loop from chaining tools at
        # machine speed. Reset at the start of every turn (see
        # stream_with_tools), so long conversations are never locked out.
        self._turn_tool_counts: Dict[str, int] = {}  # conversation_id -> calls this turn    

        # ── Ephemeral runtime-consent tier ────────────────────────────────
        # A per-server-start nonce binds session grants to THIS manager
        # process. The manager outlives shell-subprocess restarts but dies on
        # a full server restart, so a grant bound to this nonce survives the
        # shell restart that applies it yet is automatically void on the next
        # cold start — ephemerality with no on-disk lifecycle to expire.
        # The nonce is written to ~/.ziya/.session_nonce so the out-of-process
        # signer (`ziya-approve --session`) can bind a grant to it; it is NOT a
        # secret (knowing it does not help forge a grant — that still needs the
        # trust-anchor key), only fresh-per-start.
        self._session_nonce: str = secrets.token_hex(16)
        # server_name -> raw JSON session-grant record, forwarded to the
        # subprocess env at (re)spawn. In-memory only; cleared on manager exit.
        self._session_grants: Dict[str, str] = {}
        # Per-process ephemeral Ed25519 key for CLI-minted grants. The private
        # half NEVER leaves this process's memory (no disk, no env); only the
        # base64 public half is injected into subprocess spawns so they can
        # verify `cli-ephemeral` grants. This is the CLI analog of the GUI's
        # sudo-unreadable key: unreadable to the agent by process isolation
        # rather than file perms. Regenerated each manager start, so grants are
        # inherently void on the next cold start (matches the nonce lifecycle).
        from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
        self._ephemeral_privkey = Ed25519PrivateKey.generate()
        self._ephemeral_pubkey_b64: str = base64.b64encode(
            self._ephemeral_privkey.public_key().public_bytes_raw()
        ).decode("ascii")
        try:
            _nonce_path = self._state_dir / ".session_nonce"
            _nonce_path.parent.mkdir(parents=True, exist_ok=True)
            _nonce_path.write_text(self._session_nonce)
            try:
                os.chmod(_nonce_path, 0o600)
            except OSError:
                pass
        except OSError as e:
            logger.warning(f"Could not write session nonce file: {e}")

        # Drop the enterprise approval-TTL bound where the out-of-process,
        # plugin-less `ziya-approve` signer can read it. Same rationale as the
        # nonce: root's HOME is useless under sudo, so the signer reaches back
        # into the invoking user's ~/.ziya. Security does NOT depend on this
        # file — scope_approvals enforces the bound server-side and fail-closed;
        # this only lets the signer auto-stamp a compliant expires_at instead of
        # the operator having to guess --ttl-days. Written here (plugins are
        # initialized before the server/manager start in app.main).
        try:
            from app.plugins import get_max_approval_ttl
            _max_ttl = get_max_approval_ttl()
            _policy_path = self._state_dir / ".approval_max_ttl"
            if _max_ttl is not None:
                _policy_path.write_text(str(int(_max_ttl)))
                try:
                    os.chmod(_policy_path, 0o600)
                except OSError:
                    pass
            elif _policy_path.exists():
                _policy_path.unlink()  # policy relaxed — clear stale bound
        except Exception as e:
            logger.debug(f"Could not write approval policy breadcrumb: {e}")

    def _get_builtin_server_definitions(self) -> Dict[str, Dict[str, Any]]:
        """Defines configurations for built-in MCP servers."""
        builtin_servers = {}
        try:
            # Resolve the mcp_servers directory relative to this file.
            # Using __file__ instead of `import app.mcp_servers` avoids
            # resolving to a different `app` package on sys.path.
            package_dir = Path(__file__).resolve().parent.parent / "mcp_servers"

            builtin_servers["time"] = {
                "command": sys.executable,
                "args": ["-u", str(package_dir / "time_server.py")],
                "enabled": True,
                "description": "Provides current time functionality",
                "builtin": True
            }
            builtin_servers["shell"] = {
                "command": sys.executable,
                "args": ["-u", str(package_dir / "shell_server.py")],
                "workspace_scoped": True,
                "enabled": True,
                "description": "Provides shell command execution",
                "builtin": True
            }
            logger.info(f"Found built-in MCP server package at: {package_dir}")
        except ImportError:
            logger.error("Built-in MCP server package 'app.mcp_servers' not found. Built-in servers will be unavailable.")
        except Exception as e:
            
            # PCAP Analysis builtin server (disabled by default)
            builtin_servers["pcap_analysis"] = {
                "command": ["internal"],  # Special marker for direct MCP tools
                "enabled": False,  # Disabled by default
                "description": "PCAP analysis and network protocol correlation tools",
                "builtin": True
            }
            
            logger.info(f"Found built-in MCP server package at: {package_dir}")
        except ImportError:
            logger.error("Built-in MCP server package 'app.mcp_servers' not found. Built-in servers will be unavailable.")
        except Exception as e:
            logger.error(f"Error defining built-in MCP servers: {e}")
        return builtin_servers

    def _is_workspace_scoped(self, server_name: str) -> bool:
        """Check if MCP server should be instantiated per workspace."""
        config = self.server_configs.get(server_name, {})

        # Remote servers are never workspace-scoped (no subprocess cwd to manage)
        if config.get("url"):
            return False
        
        # Check explicit configuration
        if config.get("workspace_scoped") is not None:
            return config["workspace_scoped"]

        # Installed from the MCP registry: such tools resolve relative paths
        # against the subprocess cwd and refuse anything outside it, so one
        # global instance started in the first project rejects every other
        # project's files.
        if config.get("registry_provider"):
            return True
        
        # Auto-detect based on server name for known filesystem tools
        filesystem_keywords = ['workspace', 'search', 'filesystem', 'file', 'code', 'git']
        server_name_lower = server_name.lower()
        
        # Also check command/args for filesystem-related tools
        command_str = ' '.join(config.get('command', [])) if isinstance(config.get('command'), list) else str(config.get('command', ''))
        args_str = ' '.join(config.get('args', [])) if isinstance(config.get('args'), list) else ''
        full_command = (command_str + ' ' + args_str).lower()
        
        return any(keyword in server_name_lower or keyword in full_command for keyword in filesystem_keywords)

    def _find_config_file(self) -> Optional[str]:
        """Find the MCP configuration file."""
        self.config_search_paths: List[str] = []
        
        # Check current working directory
        cwd_config = Path.cwd() / "mcp_config.json"
        self.config_search_paths.append(str(cwd_config))
        if cwd_config.exists(): 
            logger.info(f"Found MCP config file at: {cwd_config}")
            return str(cwd_config)
            
        # Check project root (assuming this script is in app/mcp/)
        project_root_config = Path(__file__).resolve().parents[2] / "mcp_config.json"
        self.config_search_paths.append(str(project_root_config))
        if project_root_config.exists(): 
            logger.info(f"Found MCP config file at: {project_root_config}")
            return str(project_root_config)
            
        # Default to user's Ziya directory.  Must go through get_ziya_home() so
        # ZIYA_HOME is honored: the first-run seed writes via get_ziya_home(),
        # and a hardcoded ~/.ziya here means a ZIYA_HOME run seeds one file and
        # reads another — the seed appears to have done nothing while the
        # validator reports findings from the real config instead.
        from app.utils.paths import get_ziya_home
        user_config = get_ziya_home() / "mcp_config.json"
        self.config_search_paths.append(str(user_config))
        if user_config.exists():
            logger.info(f"Found MCP config file at: {user_config}")
            return str(user_config)
            
        logger.debug(f"No MCP config file found. Searched paths: {self.config_search_paths}")
        return None
        
    def get_config_search_info(self) -> Dict[str, Any]:
        """Get information about config file search and status."""
        return {
            "config_path": self.config_path,
            "config_exists": self.config_path and Path(self.config_path).exists() if self.config_path else False,
            "search_paths": getattr(self, 'config_search_paths', []),
            "config_error": self.config_error,
            "config_findings": getattr(self, "config_findings", []),
        }

    def _load_persisted_fingerprints(self) -> None:
        """Load the human-approved tool-fingerprint baseline from disk.

        Missing/unreadable/corrupt file is treated as "no baseline yet" —
        every server's first fingerprint this run simply becomes its
        baseline, matching pre-persistence behavior. Never raises.
        """
        try:
            if self._fingerprint_store_path.exists():
                with open(self._fingerprint_store_path, 'r') as f:
                    data = json.load(f)
                if isinstance(data, dict):
                    self._tool_fingerprints = {
                        k: v for k, v in data.items() if isinstance(v, str)
                    }
                    logger.debug(
                        f"Loaded {len(self._tool_fingerprints)} persisted tool "
                        f"fingerprint(s) from {self._fingerprint_store_path}"
                    )
        except (json.JSONDecodeError, OSError, ValueError) as e:
            logger.warning(f"Could not load persisted tool fingerprints: {e}")

    def _save_persisted_fingerprints(self, only: Optional[str] = None) -> None:
        """Persist the approved fingerprint baseline. Never raises.

        With ``only``, write that one server's entry into whatever is on disk
        and adopt the rest.  Every Ziya process shares this file; dumping this
        process's whole startup copy reverted baselines another process had
        approved since, and the server was quarantined again for a change the
        user had already accepted.
        """
        if only is not None:
            try:
                self._tool_fingerprints.update(_upd.write_baseline(
                    self._fingerprint_store_path, only, self._tool_fingerprints.get(only)))
            except OSError as e:
                logger.warning(f"Could not persist tool fingerprint for '{only}': {e}")
            return
        try:
            self._fingerprint_store_path.parent.mkdir(parents=True, exist_ok=True)
            # CWE-667 (atomic-write family, cf. PenPal #134/#143): write via
            # a temp file + atomic rename so a concurrent reader (another worker
            # under uvicorn --workers N) can never observe a half-written or
            # truncated fingerprint baseline — a torn read would silently
            # disable rug-pull detection for that server. NOTE: this is NOT
            # PenPal #131 (that finding is the MCPManager singleton lifecycle
            # lock races in toggle/initialize/shutdown, still unaddressed).
            _tmp_fp = self._fingerprint_store_path.with_suffix('.json.tmp')
            with open(_tmp_fp, 'w') as f:
                json.dump(self._tool_fingerprints, f, indent=2)
            os.replace(_tmp_fp, self._fingerprint_store_path)
        except OSError as e:
            logger.warning(f"Could not persist tool fingerprints: {e}")

    def _load_persisted_force_accepts(self) -> None:
        """Load fingerprint-bound force-accept records from disk.

        Missing/unreadable/corrupt file is treated as "no force-accepts yet".
        Never raises. Same tolerance semantics as the fingerprint baseline.
        """
        try:
            if self._force_accept_store_path.exists():
                with open(self._force_accept_store_path, 'r') as f:
                    data = json.load(f)
                if isinstance(data, dict):
                    self._force_accepted_fingerprints = {
                        k: v for k, v in data.items() if isinstance(v, str)
                    }
                    logger.debug(
                        f"Loaded {len(self._force_accepted_fingerprints)} persisted "
                        f"force-accept record(s) from {self._force_accept_store_path}"
                    )
        except (json.JSONDecodeError, OSError, ValueError) as e:
            logger.warning(f"Could not load persisted force-accepts: {e}")

    def _save_persisted_force_accepts(self) -> None:
        """Persist the force-accept records atomically. Never raises.

        Same temp+rename pattern as _save_persisted_fingerprints so a
        concurrent reader never observes a torn file (which would silently
        drop a human's persistent override).
        """
        try:
            self._force_accept_store_path.parent.mkdir(parents=True, exist_ok=True)
            _tmp = self._force_accept_store_path.with_suffix('.json.tmp')
            with open(_tmp, 'w') as f:
                json.dump(self._force_accepted_fingerprints, f, indent=2)
            os.replace(_tmp, self._force_accept_store_path)
        except OSError as e:
            logger.warning(f"Could not persist force-accepts: {e}")

    def refresh_config_path(self):
        """Re-search for config files and update the config path."""
        # Only log if path actually changes to reduce noise
        old_path = self.config_path
        self.config_path = self._find_config_file()
        if old_path != self.config_path:
            logger.info(f"Config path changed from {old_path} to {self.config_path}")
        elif old_path is None and self.config_path is None:
            logger.debug("No MCP config file found in standard locations")
        else:
            logger.debug(f"Config path unchanged: {self.config_path}")

    def _apply_escalation_overlay(self, server_env: Dict[str, str], server_name: str) -> None:
        """Overlay escalation env onto a subprocess spawn env, in place.

        This MUST run on every code path that spawns a server subprocess
        (both ``initialize`` and the workspace-scoped spawn in
        ``_get_or_create_workspace_client``), or escalations silently fail to
        reach the subprocess that actually runs commands. It is factored out
        precisely so the two spawn paths cannot drift apart.

        Three layers, in order:
          1. ESCALATION_ENV_KEYS from os.environ (task-scope sig + values, so a
             task's signature reaches the subprocess paired with the exact
             escalation values it authorizes).
          2. The current session nonce - the manager is the authority for it,
             so it wins over any stale inherited ZIYA_SESSION_NONCE.
          3. A held session grant (if any) plus its escalation delta injected
             into the spawn env, so the escalated values (e.g.
             ALLOWED_INTERPRETERS=...,perl) reach the subprocess FROM THE GRANT,
             never from the durable config. This is what makes an ephemeral
             grant work with a clean config file.

        The manager does NOT adjudicate: it injects the delta the grant claims,
        then the subprocess re-derives the delta from this env and re-verifies
        the grant signature over it (is_env_scope_authorized ->
        verify_session_grant). If the injected values produced a delta wider
        than what was signed, verification fails and the subprocess clamps to
        the floor, so injection cannot widen scope. Per-key SET (not union
        with config) keeps the re-derived delta equal to the signed delta; the
        floor is still unioned in by WritePolicyManager.merge_env_overrides.
        """
        from app.config.scope_canonical import (
            ESCALATION_ENV_KEYS, SESSION_NONCE_ENV_KEY, SESSION_GRANT_ENV_KEY,
            EPHEMERAL_PUBKEY_ENV_KEY, PUBLIC_KEY_ENV_KEY,
        )
        for key in ESCALATION_ENV_KEYS:
            if key in os.environ:
                server_env[key] = os.environ[key]

        server_env[SESSION_NONCE_ENV_KEY] = self._session_nonce
        # Inject the per-process ephemeral PUBLIC key so the subprocess can
        # verify cli-ephemeral grants. The private half never leaves memory;
        # the agent cannot forge a grant that verifies against this, and a
        # replayed grant fails on the nonce above.
        server_env[EPHEMERAL_PUBKEY_ENV_KEY] = self._ephemeral_pubkey_b64
        # The durable signature's trust anchor.  The subprocess reads the
        # public-key path from its environment, and a server's config env is
        # laid over the inherited one, so a path written into
        # mcp_config.json beside values signed with the matching private key
        # made a self-signed escalation verify.  Set or delete it from this
        # process's own environment, as with the nonce above.
        if PUBLIC_KEY_ENV_KEY in os.environ:
            server_env[PUBLIC_KEY_ENV_KEY] = os.environ[PUBLIC_KEY_ENV_KEY]
        else:
            server_env.pop(PUBLIC_KEY_ENV_KEY, None)
        _grant = self._session_grants.get(server_name)
        if _grant:
            server_env[SESSION_GRANT_ENV_KEY] = _grant
            try:
                _delta = json.loads(_grant).get("delta", {})
            except (ValueError, TypeError, json.JSONDecodeError):
                _delta = {}
            for _k, _v in (_delta.items() if isinstance(_delta, dict) else []):
                if _k == "YOLO_MODE":
                    server_env["YOLO_MODE"] = "true" if _v else "false"
                elif isinstance(_v, list):
                    server_env[_k] = ",".join(str(x) for x in _v)
        # Unconflate file_write and shell write policy: forward the project's
        # unsigned writePolicy to the shell via the non-gated
        # ZIYA_PROJECT_WRITE_PATHS channel. See _apply_project_write_paths.
        self._apply_project_write_paths(server_env, server_name)

    def _apply_project_write_paths(self, server_env: Dict[str, str], server_name: str) -> None:
        """Set ZIYA_PROJECT_WRITE_PATHS on the shell spawn env from the decrypted
        project writePolicy — or delete it. Never trusts an inbound value.

        Multi-project safety: the main process serves several workspaces, so we
        must NOT read (or mutate) the shared get_write_policy_manager() singleton
        — it is loaded for whatever project last touched it. We resolve the
        policy in a THROWAWAY WritePolicyManager instance keyed to THIS spawn's
        workspace root, so concurrent shell spawns for different projects never
        bleed each other's paths.
        """
        from app.config.scope_canonical import (
            PROJECT_DIRECT_WRITE_MODE_ENV_KEY,
            PROJECT_WRITE_PATHS_ENV_KEY,
        )
        # Always clear any inbound (possibly config-forged) value first so a
        # value hand-written into mcp_config.json can never survive to the
        # subprocess. Only the shell server receives the channel.
        server_env.pop(PROJECT_WRITE_PATHS_ENV_KEY, None)
        server_env.pop(PROJECT_DIRECT_WRITE_MODE_ENV_KEY, None)
        if server_name != "shell":
            return
        project_root = (
            server_env.get("ZIYA_USER_CODEBASE_DIR")
            or os.environ.get("ZIYA_USER_CODEBASE_DIR")
            or ""
        )
        if not project_root:
            return
        try:
            from app.config.write_policy import WritePolicyManager
            # Throwaway instance — decrypts project.json for THIS root here in
            # the trusted parent (which holds the KEK) without disturbing the
            # shared singleton other projects rely on.
            pm = WritePolicyManager()
            pm._ensure_loaded_for_root(project_root)
            policy = pm.get_effective_policy() or {}
        except Exception as _e:  # noqa: BLE001 — never block spawn on policy read
            logger.debug(f"project write-path injection skipped: {_e}")
            return
        entries: List[str] = []
        entries.extend(policy.get("safe_write_paths") or [])
        entries.extend(policy.get("allowed_write_patterns") or [])
        # De-dup, preserve order.
        seen: set = set()
        deduped = [e for e in entries if e and not (e in seen or seen.add(e))]
        if deduped:
            server_env[PROJECT_WRITE_PATHS_ENV_KEY] = ",".join(deduped)
        # "All files" lets file_write write any project file; forward it so
        # shell writes (cp, mv, rm, ...) get the same reach.
        if policy.get("direct_write_mode") == "all_files":
            server_env[PROJECT_DIRECT_WRITE_MODE_ENV_KEY] = "all_files"

    def _get_lifecycle_lock(self) -> asyncio.Lock:
        """Return the process-wide lifecycle lock, creating it lazily on the
        first async caller (bound to the then-running event loop). PenPal #131.
        """
        if self._lifecycle_lock is None:
            self._lifecycle_lock = asyncio.Lock()
        return self._lifecycle_lock

    async def initialize(self) -> bool:
        """Initialize once under the lifecycle lock; shutdown permits a reload."""
        async with self._get_lifecycle_lock():
            # Other callers may have queued while startup was connecting.
            # Serialization alone must not let each replace the live clients.
            if self.is_initialized:
                return True
            return await self._initialize_locked()

    async def _initialize_locked(self) -> bool:
        """
        Initialize the MCP manager and connect to configured servers.
        
        Returns:
            bool: True if initialization successful
        """
        # Check if MCP is enabled
        if not ziya_env("ZIYA_ENABLE_MCP"):
            logger.info("MCP is disabled. Use --mcp flag to enable MCP integration.")
            self.is_initialized = False
            return False
        
        # Re-search for config files in case new ones were added
        self.refresh_config_path()
        
        # Load configuration
        server_configs = self.builtin_server_definitions.copy()
        # Provenance of each entry, shown in the MCP status modal's expanded
        # panel. Kept beside server_configs, not inside it, so it is never
        # written back to mcp_config.json or shown as part of the stanza.
        server_sources: Dict[str, Dict[str, Any]] = {n: {"kind": "builtin"} for n in server_configs}
        logger.debug(f"Initialized with {len(server_configs)} built-in server definitions.")

        # Merge servers contributed by active config providers (e.g. an
        # enterprise plugin's get_defaults()['mcp']). This lets a deployment
        # ship an MCP server as a first-class default — connected
        # automatically when its command is on PATH, silently skipped via the
        # existing shutil.which() check below when it isn't — without ever
        # requiring the user to open or edit an mcp_config.json. Community
        # config providers supply no 'mcp' key, so this is a no-op there.
        try:
            from app.plugins import get_active_config_providers
            for provider in get_active_config_providers():
                mcp_defaults = provider.get_defaults().get("mcp", {})
                provider_servers = mcp_defaults.get("server_configs", {})
                for name in mcp_defaults.get("default_servers", []):
                    if name in provider_servers and name not in server_configs:
                        server_configs[name] = {**provider_servers[name], "builtin": False}
                        server_sources[name] = {
                            "kind": "plugin",
                            "provider": getattr(provider, "name", None) or type(provider).__name__,
                        }
                        logger.debug(f"Merged provider-contributed MCP server: '{name}'")
        except Exception as e:
            logger.warning(f"Error merging provider-contributed MCP servers: {e}")

        if self.config_path and os.path.exists(self.config_path):
            logger.debug(f"Loading user MCP configuration from: {self.config_path}")
            raw_config_text = ""
            whitespace_warning: Optional[str] = None
            whitespace_first_line: Optional[int] = None
            try:
                with open(self.config_path, 'r', encoding='utf-8-sig') as f:
                    raw_config_text = f.read()
                # Tolerates U+00A0 and other Unicode whitespace between tokens
                # (common in text pasted from a browser); string values untouched.
                from app.utils.json_whitespace import loads_tolerant
                _loaded = loads_tolerant(raw_config_text)
                user_config_data = _loaded.data
                if _loaded.changes:
                    whitespace_warning = _loaded.warning
                    whitespace_first_line = _loaded.changes[0].line
                    logger.warning(
                        f"MCP config {self.config_path}: {whitespace_warning} "
                        f"(file not rewritten)"
                    )
                self.config_error = None  # Clear any previous error on successful parse
            except json.JSONDecodeError as e:
                logger.error(f"Invalid JSON in MCP config file {self.config_path}: {e}")
                logger.error(f"Line {e.lineno}, Column {e.colno}: {e.msg}")
                logger.warning("Skipping malformed config file, using built-in defaults only")
                self.config_error = f"Syntax error in {self.config_path} — line {e.lineno}, column {e.colno}: {e.msg}"
                from app.utils.json_whitespace import whitespace_hint
                _hint = whitespace_hint(raw_config_text, e)
                if _hint:
                    self.config_error += f" ({_hint})"
                user_config_data = {}
            except (OSError, PermissionError, UnicodeDecodeError) as e:
                logger.error(f"Error reading MCP config from {self.config_path}: {e}")
                logger.warning("Skipping unreadable config file, using built-in defaults only")
                self.config_error = f"Failed to read {self.config_path}: {e}"
                user_config_data = {}

            # Per-entry validation of a file that parsed. Advisory only: this
            # never rejects a server the loader below would accept, it only
            # explains entries that are silently unusable. Failure to validate
            # must not break startup, hence the broad guard.
            try:
                from app.mcp.config_validation import validate_config
                self.config_findings = validate_config(
                    user_config_data, raw_config_text
                )
                if self.config_findings:
                    _errs = sum(
                        1 for f in self.config_findings
                        if f.get("severity") == "error"
                    )
                    logger.warning(
                        f"MCP config validation: {len(self.config_findings)} "
                        f"problem(s) in {self.config_path} ({_errs} blocking)"
                    )
            except Exception as e:  # noqa: BLE001
                logger.warning(f"MCP config validation skipped: {e}")
                self.config_findings = []
            if whitespace_warning:
                # Non-fatal: the file loaded. Listed first so it is seen before
                # per-entry findings that may cite the same lines.
                self.config_findings.insert(0, {
                    "server": "",
                    "code": "nonascii_whitespace",
                    "severity": "warning",
                    "summary": "Non-ASCII whitespace between JSON tokens",
                    "detail": (
                        f"{whitespace_warning}. Loaded as if they were plain "
                        "spaces; the file was not rewritten. Replace them with "
                        "ordinary spaces to make it valid JSON."
                    ),
                    "line": whitespace_first_line,
                    "suggestion": None,
                })
            
            try:
                user_servers = user_config_data.get("mcpServers", {})
                
                for name, user_cfg in user_servers.items():
                    if not isinstance(user_cfg, dict):
                        logger.info(f"MCP server '{name}' skipped: config must be a JSON object, got {type(user_cfg).__name__}")
                        continue

                    # Keys other harnesses write that Ziya reads only through a
                    # compatibility shim: a stanza carrying them was most likely
                    # copied from that harness's config. Captured before the
                    # shims below rename or pop them.
                    _foreign_keys = [k for k in ("transportType", "disabled") if k in user_cfg]

                    # Registry installs (amazon_registry, official_mcp) persist the
                    # endpoint as "remote_url"; every consumer below keys on "url".
                    # Aliased BEFORE the launch-key check, or a stanza with only
                    # remote_url is skipped here as having no way to start.
                    if not user_cfg.get("url") and user_cfg.get("remote_url"):
                        user_cfg["url"] = user_cfg["remote_url"]

                    # Kiro / Q Developer write "transportType" where the client
                    # reads "transport" (sse vs. streamable-http for URL servers;
                    # unused for stdio). Same compatibility shim as "disabled".
                    if "transport" not in user_cfg and isinstance(user_cfg.get("transportType"), str):
                        user_cfg["transport"] = user_cfg["transportType"]
                    # Claude Code / VS Code select it with "type" ("http",
                    # "sse"; "stdio" needs nothing).  Unread before, so a
                    # copied "type": "sse" server was spoken to as
                    # streamable-http.
                    _type_transport = {"http": "streamable-http", "streamable-http": "streamable-http", "sse": "sse"}
                    if "transport" not in user_cfg and user_cfg.get("type") in _type_transport:
                        user_cfg["transport"] = _type_transport[user_cfg["type"]]

                    # A stanza overriding a built-in server needs no launch key:
                    # the built-in definition supplies command/args (and the
                    # merge below re-asserts them). shell_config._ensure_shell_env
                    # writes exactly that shape (enabled/description/env), so
                    # skipping it here dropped the user's allowlist and its
                    # ZIYA_SCOPE_SIG on every start while GET /shell-config kept
                    # displaying them from the file.
                    _overrides_builtin = name in server_configs and server_configs[name].get("builtin")
                    if (not _overrides_builtin and "command" not in user_cfg
                            and "url" not in user_cfg and "installation_path" not in user_cfg):
                        logger.info(f"MCP server '{name}' skipped: missing 'command' (or 'url') in config")
                        continue

                    # RESILIENCE: Normalize command format
                    # MCP protocol expects: command = string, args = array
                    # But some configs incorrectly have: command = array
                    if "command" in user_cfg:
                        command = user_cfg["command"]
                        if isinstance(command, list):
                            logger.warning(f"Server '{name}' has command as array (incorrect format), normalizing...")
                            if len(command) > 0:
                                # Split into command (first element) and args (rest)
                                user_cfg["command"] = command[0]
                                if len(command) > 1:
                                    # Merge with existing args if present
                                    existing_args = user_cfg.get("args", [])
                                    user_cfg["args"] = command[1:] + existing_args
                                logger.info(f"Normalized '{name}': command='{command[0]}', args={user_cfg.get('args', [])}")
                            else:
                                logger.error(f"Server '{name}' has empty command array, skipping")
                                continue
                        elif not isinstance(command, str):
                            logger.error(f"Server '{name}' has invalid command type {type(command)}, skipping")
                            continue
                    
                    # RESILIENCE: Ensure args is an array if present
                    if "args" in user_cfg and user_cfg["args"] is None:
                        # str(None) is "None", which the coercion below passed
                        # to the server process as a real argument. An explicit
                        # null means "no arguments".
                        logger.warning(f"Server '{name}' has null args, treating as no arguments")
                        user_cfg["args"] = []
                    elif "args" in user_cfg and not isinstance(user_cfg["args"], list):
                        logger.warning(f"Server '{name}' has non-array args, converting to list")
                        user_cfg["args"] = [str(user_cfg["args"])]

                    # Compatibility: Q Developer / Claude Code use "disabled" instead of "enabled".
                    # Normalize so the rest of the code only checks "enabled".
                    if "disabled" in user_cfg and "enabled" not in user_cfg:
                        user_cfg["enabled"] = not user_cfg.pop("disabled")
                        logger.debug(f"Server '{name}': normalized 'disabled' to enabled={user_cfg['enabled']}")
                    
                    if name in server_configs and server_configs[name].get("builtin"):
                        logger.debug(f"User configuration for '{name}' overrides built-in server.")
                        updated_config = server_configs[name].copy()
                        updated_config.update(user_cfg)
                        
                        # CRITICAL: For builtin servers, ensure script path is valid.
                        # User configs (persisted in mcp_config.json) may have stale
                        # relative or absolute paths that don't resolve correctly
                        # (e.g. from a different working directory or workspace).
                        if "args" in updated_config and len(updated_config["args"]) > 0:
                            script_arg = updated_config["args"][-1]  # Last arg is typically the script
                            if script_arg.endswith('.py') and (not os.path.isabs(script_arg) or not os.path.isfile(script_arg)):
                                # Replace with known-good path from builtin definition
                                builtin_args = server_configs[name].get("args", [])
                                if builtin_args:
                                    updated_config["args"] = builtin_args
                                    logger.debug(f"Preserved absolute script path for builtin server '{name}': {builtin_args[-1]}")
                        
                        # Also preserve the builtin command (sys.executable) — user
                        # configs may have stale "python" or "python3" strings that
                        # resolve to a different interpreter.
                        if "command" in server_configs[name]:
                            updated_config["command"] = server_configs[name]["command"]

                        updated_config["builtin"] = True 
                        server_configs[name] = updated_config
                        server_sources[name] = {"kind": "builtin", "overridden_in": self.config_path}
                    else:
                        logger.debug(f"Loaded user-defined server: '{name}'")
                        server_configs[name] = {**user_cfg, "builtin": False}
                        server_sources[name] = {"kind": "config_file", "file": self.config_path}
                        if user_cfg.get("registry_provider"):
                            server_sources[name]["kind"] = "registry"
                    if _foreign_keys:
                        server_sources[name]["foreign_keys"] = _foreign_keys
                
                logger.debug(f"Loaded {len(user_servers)} user server configurations from {self.config_path}. Total servers: {len(server_configs)}")
            except (KeyError, TypeError, ValueError, AttributeError) as e:
                logger.error(f"Error loading user MCP config from {self.config_path}: {e}")
        else:
            if self.config_path:
                logger.debug(f"No MCP config file found at {self.config_path}. Using built-in server defaults.")
            else:
                logger.debug(f"No MCP configuration file found. Searched: {getattr(self, 'config_search_paths', [])}. Using built-in server defaults.")
        self.server_configs = server_configs # Store the final merged configs
        self.server_sources = server_sources
    
        # Apply persisted enable/disable overrides from previous toggle_server calls.
        # This ensures reinitialize doesn't undo user toggles.
        for srv_name, is_enabled in self._server_enabled_overrides.items():
            if srv_name in self.server_configs:
                self.server_configs[srv_name]["enabled"] = is_enabled
                logger.info(f"Applied persisted override: {srv_name} enabled={is_enabled}")
    
        try:
            # Connect to each configured server
            connection_tasks = []

            # Per-entry setup lives in a nested function rather than inline in
            # the loop, so an unanticipated exception while preparing ONE server
            # is attributed to that server instead of aborting the whole loop:
            # the outer try/except returns False on ANY exception, so a single
            # malformed entry (e.g. "env": null) previously cost the user every
            # other MCP server, with one terminal line as the only evidence.
            # Registers into self.clients / connection_tasks directly, exactly
            # as the inline body did; an early return skips one entry.
            def _prepare_and_queue_server(server_name, server_config):
                if not server_config.get("enabled", True):
                    logger.debug(f"MCP server {server_name} is disabled, skipping")
                    return
                
                # Environment for the server process.  A builtin server is
                # Ziya's own code and keeps the whole environment (the shell
                # server runs the user's commands with it).  Any other server
                # gets only what its config entry names; MCPClient lays that
                # over a copy of the parent environment with credentials
                # removed (build_mcp_subprocess_env).  Seeding this from
                # os.environ made every variable "configured", which put each
                # removed credential back (ASR F-003).  The "builtin" flag is
                # set by the config loader, never taken from a config file.
                _is_builtin = bool(server_config.get("builtin", False))
                server_env = os.environ.copy() if _is_builtin else {}
                # A null or non-dict "env" raised TypeError here, and the whole
                # server loop runs inside one try/except that returns False —
                # so one malformed entry silently cost the user every other MCP
                # server, with a single terminal line as the only evidence.
                # validate_config only warns about this; it never rejects it.
                env_overrides = server_config.get("env")
                if isinstance(env_overrides, dict):
                    server_env.update(env_overrides)
                elif env_overrides is not None:
                    logger.warning(
                        f"Server '{server_name}': 'env' must be an object, got "
                        f"{type(env_overrides).__name__} — ignoring it"
                    )
                if not _is_builtin and not getattr(self, "_withheld_env_logged", False):
                    from app.mcp.client import withheld_env_names
                    _withheld = withheld_env_names()
                    if _withheld:
                        self._withheld_env_logged = True
                        logger.info(
                            "MCP servers other than Ziya's own are started without "
                            f"{len(_withheld)} credential variable(s) of this environment "
                            f"({', '.join(_withheld)}). To give one to a server, set it in "
                            "that server's \"env\" or name it in ZIYA_MCP_ENV_PASSTHROUGH.")

                # Task-level permission escalations (set by apply_task_permissions
                # in cmd_task) must win over persisted server config values.
                # The authoritative key set lives in scope_canonical so the
                # parent (here), the verifier (shell_server), and the signer
                # (ziya-approve) cannot drift. It includes ZIYA_SCOPE_SIG so a
                # task's signature reaches the subprocess paired with the exact
                # escalation values it authorizes.
                self._apply_escalation_overlay(server_env, server_name)

                # Verify server command exists
                command = server_config.get("command")
                args = server_config.get("args", [])
                url = server_config.get("url")
                
                # Remote URL-based server: skip command validation, go straight to client creation
                if url:
                    enhanced_config = server_config.copy()
                    enhanced_config["name"] = server_name
                    # Apply auth token if configured
                    # A bare string ("auth": "midway") is valid for the client;
                    # str.get would raise here and demote the entry to a stub.
                    auth_config = server_config.get("auth")
                    if isinstance(auth_config, dict) and auth_config.get("type") == "bearer":
                        token = _resolve_bearer_token(server_name, auth_config)
                        if token:
                            enhanced_config["auth_token"] = token
                    client = MCPClient(enhanced_config)
                    self.clients[server_name] = client
                    connection_tasks.append(self._connect_server(server_name, client))
                    return

                # Pre-validate command and script paths for clear diagnostics (stdio servers only)
                if command and not server_config.get("builtin", False):
                    import shutil
                    failure: Optional[Dict[str, Any]] = None
                    expanded_command = os.path.expanduser(command)
                    if not os.path.isabs(expanded_command) and not shutil.which(expanded_command):
                        failure = {
                            "code": "command_not_on_path",
                            "summary": f"Command not found on PATH: {command}",
                            "detail": (
                                f"Ziya could not launch '{command}', so this server was "
                                f"skipped before any process was created. There are no "
                                f"logs because nothing ever ran."
                            ),
                            "searched": (os.environ.get("PATH", "") or "").split(os.pathsep),
                            "hint": _install_hint_for_command(expanded_command),
                        }
                    elif os.path.isabs(expanded_command) and not os.path.isfile(expanded_command):
                        failure = {
                            "code": "command_missing_at_path",
                            "summary": f"No such file: {command}",
                            "detail": (
                                f"The configured command is an absolute path that does "
                                f"not exist, so no process was created."
                            ),
                            "searched": [expanded_command],
                            "hint": "Correct the 'command' path in your MCP config.",
                        }
                    if failure is None:
                        for arg in args:
                            expanded_arg = os.path.expanduser(arg)
                            if os.path.isabs(expanded_arg) and expanded_arg.endswith(('.py', '.js')) and not os.path.isfile(expanded_arg):
                                failure = {
                                    "code": "script_not_found",
                                    "summary": f"Server script not found: {arg}",
                                    "detail": (
                                        f"The command exists but the script it was given "
                                        f"does not, so no process was created."
                                    ),
                                    "searched": [expanded_arg],
                                    "hint": "Correct the script path in your MCP config.",
                                }
                                break
                    if failure is not None:
                        # Register a non-connecting client so the failure is
                        # retrievable from /servers/{name}/details instead of
                        # 404-ing into an empty Logs pane. connect() is never
                        # called on it (see MCPClient.connect).
                        logger.info(
                            f"MCP server '{server_name}' not started: {failure['summary']}"
                        )
                        stub_config = server_config.copy()
                        stub_config["name"] = server_name
                        stub = MCPClient(stub_config)
                        stub.preflight_failure = failure
                        stub.startup_stage = "preflight"
                        stub.logs.append(f"ERROR: {failure['summary']}")
                        stub.logs.append(f"INFO: {failure['detail']}")
                        self.clients[server_name] = stub
                        return

                if command:
                    # For built-in servers, the command path is already absolute.
                    # For user-defined relative paths, MCPClient will resolve them.
                    if not server_config.get("builtin", False): # For non-builtin, check if script exists if relative
                        script_path_part = args[-1] if args else None
                        if script_path_part:
                            expanded_script = os.path.expanduser(script_path_part)
                            is_path = expanded_script.startswith(('/', '~/', './', '../'))
                            is_pkg_name = not is_path
                            if not is_pkg_name and not os.path.isabs(expanded_script) and not os.path.isfile(expanded_script):
                                proj_root_for_check = Path(__file__).resolve().parents[2]
                                potential_user_script_path = proj_root_for_check / script_path_part
                                if not potential_user_script_path.exists():
                                    logger.error(f"User-defined MCP server script not found: {script_path_part} (checked relative to {proj_root_for_check})")
                                    return
                                return
                    elif server_config.get("builtin", False):
                        # For built-in, args[-1] should be the absolute path to the script
                        builtin_script_path = args[-1] if args else ""
                        if not Path(builtin_script_path).exists():
                            logger.error(f"Built-in MCP server script not found at resolved path: {builtin_script_path}")
                            return
                
                # Pass the environment to the client
                enhanced_config = server_config.copy()
                enhanced_config["env"] = server_env
                enhanced_config["name"] = server_name  # Add server name to config
                
                # Add external server specific configuration
                # Handle both string command and array args for keyword detection
                command_str = command if isinstance(command, str) else (' '.join(command) if isinstance(command, list) else '')
                args_str = ' '.join(args) if isinstance(args, list) else ''
                full_command = f"{command_str} {args_str}"
                
                if any(keyword in full_command.lower() for keyword in ['fetch', 'uvx', 'npx']):
                    enhanced_config["external_server"] = True
                    enhanced_config["max_retries"] = 5
                    enhanced_config["timeout"] = 60
                    enhanced_config["enable_response_cleaning"] = True
                    logger.debug(f"Configured {server_name} as external server with enhanced settings")
                
                # Static bearer token for remote MCP servers (OAuth sign-in is
                # separate: app.utils.mcp_oauth, wired in MCPClient._connect_remote).
                # Config:  "auth": {"type": "bearer", "token": "..."}
                # Or env:  "auth": {"type": "bearer", "token_env": "MY_TOKEN_VAR"}
                auth_config = server_config.get("auth")
                if isinstance(auth_config, dict) and auth_config.get("type") == "bearer":
                    token = _resolve_bearer_token(server_name, auth_config)
                    if token:
                        enhanced_config["auth_token"] = token
                        logger.debug(f"Configured bearer token for {server_name}")

                client = MCPClient(enhanced_config)
                self.clients[server_name] = client
                connection_tasks.append(self._connect_server(server_name, client))

            for server_name, server_config in self.server_configs.items():
                try:
                    _prepare_and_queue_server(server_name, server_config)
                except Exception as e:  # noqa: BLE001 — see _register_setup_failure_stub
                    # Contained to this entry: the remaining servers are still
                    # prepared, and the failure is recorded where the GUI can
                    # find it rather than only in the terminal.
                    self._register_setup_failure_stub(server_name, server_config, e)
            
            # Wait for all connections to complete
            results = []
            if connection_tasks:
                results = await asyncio.gather(*connection_tasks, return_exceptions=True)
                # Invalidate cache after initial connections are established
                self.invalidate_tools_cache()
            
            # Log connection results
            successful_connections = sum(1 for result in results if result is True)
            builtin_count = sum(1 for cfg in self.server_configs.values() if cfg.get("builtin", False))
            user_count = len(self.server_configs) - builtin_count
            
            # Count disabled servers (not attempted)
            disabled_count = sum(
                1 for cfg in self.server_configs.values()
                if not cfg.get("enabled", True)
            )

            # Build summary of connected servers and total tool count
            server_summary = []
            total_tools = 0
            for server_name, client in self.clients.items():
                if client.is_connected:
                    n = len(client.tools)
                    total_tools += n
                    server_summary.append(f"{server_name} ({n} tools)")
            
            logger.info(f"MCP: {len(server_summary)} servers, {total_tools} tools active"
                        + (f" ({disabled_count} servers disabled)" if disabled_count else ""))
            logger.debug(f"MCP server details: {', '.join(server_summary)}")
            
            self.is_initialized = True
            return True
        except Exception as e:  # Intentionally broad: server lifecycle orchestration catches varied OS/transport/auth errors
            logger.error(f"Error initializing MCP manager: {str(e)}")
            return False

    def _register_setup_failure_stub(
        self, server_name: str, server_config: Dict[str, Any], error: BaseException
    ) -> None:
        """Record a per-entry setup failure against the entry that caused it.

        Reuses the preflight stub mechanism: a non-connecting MCPClient stays in
        self.clients so GET /servers/{name}/details returns the reason instead
        of 404-ing into an empty Logs pane, and preflight_failure makes
        connect() terminal, so a health check or reconnect cannot respawn a
        server whose configuration cannot be prepared.

        The catch that calls this is deliberately broad — containing the
        exceptions we did NOT anticipate is its entire purpose. Stub
        construction is guarded separately, because a config pathological
        enough to break setup could also break MCPClient.__init__, and losing
        the diagnostic would put us back where we started.
        """
        logger.error(
            f"MCP server '{server_name}' setup failed, skipping it "
            f"(other servers unaffected): {type(error).__name__}: {error}"
        )
        failure = {
            "code": "setup_failed",
            "summary": f"Server setup failed: {type(error).__name__}: {error}",
            "detail": (
                "Ziya could not prepare this server's configuration, so no "
                "process was created. Other MCP servers are unaffected."
            ),
            "hint": (
                "Check this server's entry in your MCP config for malformed "
                "values (env, args, auth)."
            ),
        }
        try:
            stub_config = dict(server_config)
            stub_config["name"] = server_name
            stub = MCPClient(stub_config)
            stub.preflight_failure = failure
            stub.startup_stage = "config"
            stub.logs.append(f"ERROR: {failure['summary']}")
            stub.logs.append(f"INFO: {failure['detail']}")
            self.clients[server_name] = stub
        except Exception as stub_error:  # noqa: BLE001
            logger.error(
                f"Could not register a diagnostic stub for '{server_name}': "
                f"{stub_error}"
            )
    
    async def _cleanup_stuck_external_servers(self):
        """Acquire the lifecycle lock so the detached cleanup task never walks
        self.clients while shutdown() clears it (RuntimeError: dict changed
        size during iteration). PenPal #131 [CWE-667]."""
        async with self._get_lifecycle_lock():
            await self._cleanup_stuck_external_servers_locked()

    async def _cleanup_stuck_external_servers_locked(self):
        """Cleanup external servers that may be stuck or unresponsive."""
        for server_name, client in self.clients.items():
            server_config = self.server_configs.get(server_name, {})
            
            # Identify external servers by command patterns
            command = server_config.get("command", [])
            is_external = any(keyword in ' '.join(command).lower() 
                            for keyword in ['fetch', 'uvx', 'npx', 'node'])
            
            if is_external and hasattr(client, '_consecutive_failures'):
                if client._consecutive_failures >= 5:
                    logger.warning(f"Restarting stuck external server: {server_name}")
                    
                    try:
                        await client.disconnect()
                        # Give external process time to cleanup
                        await asyncio.sleep(2.0)
                        
                        success = await client.connect()
                        if success:
                            logger.info(f"Successfully restarted external server: {server_name}")
                            client._consecutive_failures = 0
                    except (OSError, RuntimeError, asyncio.TimeoutError) as e:
                        logger.error(f"Failed to restart external server {server_name}: {e}")
                        self._failed_servers[server_name] = time.time()
    
    async def _ensure_client_healthy(self, client: 'MCPClient') -> bool:
        """Ensure client is healthy, reconnect if necessary."""
        server_name = getattr(client, 'server_name', client.server_config.get('name', 'unknown'))
        
        # Skip servers that have failed too many times
        failed_at = self._failed_servers.get(server_name)
        if failed_at is not None:
            elapsed = time.time() - failed_at
            if elapsed < self._failed_server_ttl:
                logger.debug(f"Server {server_name} is in failed state ({elapsed:.0f}s / {self._failed_server_ttl:.0f}s TTL), skipping health check")
                return False
            # TTL expired — give the server another chance (half-open state)
            logger.info(f"Server {server_name} failed state expired after {elapsed:.0f}s, allowing retry")
            del self._failed_servers[server_name]
            self._reconnection_failures.pop(server_name, None)
        
        # Prevent rapid reconnection attempts (minimum 30 seconds between attempts)
        last_attempt = self._reconnection_attempts.get(server_name, 0)
        if time.time() - last_attempt < 30:
            logger.debug(f"Skipping reconnection attempt for {server_name} - too recent ({time.time() - last_attempt:.1f}s ago)")
            return False
            
        if not client.is_connected or (hasattr(client, '_is_process_healthy') and not client._is_process_healthy()):
            logger.warning(f"Client {server_name} unhealthy, attempting reconnection")
            
            # Record this reconnection attempt
            self._reconnection_attempts[server_name] = time.time()
            
            try:
                await client.disconnect()
                success = await client.connect()
                if success:
                    logger.info(f"Client {server_name} reconnection successful")
                    # Invalidate tools cache to reload capabilities
                    self.invalidate_tools_cache()
                    # Reset failure count on successful reconnection
                    self._reconnection_failures.pop(server_name, None)
                    return True
                else:
                    logger.error(f"Client {server_name} reconnection failed")
                    
                    # Track failed attempts - if too many, disable this server
                    self._reconnection_failures[server_name] = self._reconnection_failures.get(server_name, 0) + 1
                    
                    if self._reconnection_failures[server_name] >= 3:
                        logger.error(f"Server {server_name} failed {self._reconnection_failures[server_name]} times, disabling")
                        self._failed_servers[server_name] = time.time()
                    return False
            except (OSError, RuntimeError, asyncio.TimeoutError) as e:
                logger.error(f"Error during client reconnection for {server_name}: {e}")
                return False
        return True
    
    async def shutdown(self):
        """Acquire the lifecycle lock, then tear down all connections. PenPal #131."""
        async with self._get_lifecycle_lock():
            await self._shutdown_locked()

    async def _shutdown_locked(self):
        """Shutdown all MCP connections."""
        disconnect_tasks = []
        for client in self.clients.values():
            disconnect_tasks.append(client.disconnect())
        
        # Shutdown workspace-scoped instances
        for server_instances in self.workspace_scoped_clients.values():
            for client in server_instances.values():
                disconnect_tasks.append(client.disconnect())
        
        if disconnect_tasks:
            await asyncio.gather(*disconnect_tasks, return_exceptions=True)
        
        if self._workspace_reaper_task and not self._workspace_reaper_task.done():
            self._workspace_reaper_task.cancel()
        self._workspace_reaper_task = None

        self.clients.clear()
        self.workspace_scoped_clients.clear()
        self.invalidate_tools_cache()  # Invalidate cache when clients change
        self.is_initialized = False
        logger.info("MCP Manager shutdown complete")
    
    def apply_session_grant(self, server_name: str) -> Optional[Dict[str, Any]]:
        """Load a signed session grant from disk into in-memory transport state.

        Reads ~/.ziya/session_grant_<server>.json (written out-of-process by
        ``ziya-approve --session``) and stashes the raw record so it is
        forwarded into the subprocess env at the next (re)spawn, alongside the
        current session nonce. Returns the parsed record on success, or None
        when no grant file is present or it is unreadable/malformed.

        Validity is deliberately NOT adjudicated here: the manager is an
        unauthenticated transport, so it must not be the authority. The
        subprocess re-verifies the grant against the trust anchor (root key for
        the default provider) at init and fails closed if the signature, nonce,
        or scope_hash does not check out. The manager merely carries it.
        """
        from app.utils.paths import get_ziya_home
        grant_path = get_ziya_home() / f"session_grant_{server_name}.json"
        try:
            raw = grant_path.read_text()
        except OSError:
            return None
        try:
            record = json.loads(raw)
        except (ValueError, json.JSONDecodeError):
            logger.warning(f"Malformed session grant file ignored: {grant_path}")
            return None
        self._session_grants[server_name] = raw
        logger.info(
            f"Loaded session grant for '{server_name}' "
            f"(provider={record.get('provider')}, granted_by={record.get('granted_by')})"
        )
        return record

    def mint_shell_session_grant(
        self, server_name: str, requested_env: Dict[str, str]
    ) -> Optional[Dict[str, Any]]:
        """Mint an in-process ``cli-ephemeral`` grant for `requested_env`.

        Called ONLY from the interactive CLI's TTY-stdin ``/shell`` handler —
        never from the model path — so "a human typed it" is the trust anchor.
        The delta is derived exactly as the subprocess will re-derive it
        (parse_env_scope -> compute_delta), so the signed scope_hash matches
        byte-for-byte. Signing uses the per-process ephemeral key whose private
        half never leaves this process; the subprocess verifies against the
        public half injected at spawn.

        Returns the escalation delta that was granted, or None when
        `requested_env` is within the floor (no grant needed — any prior grant
        for this server is cleared so it reverts cleanly to the floor).
        """
        from app.config.scope_canonical import (
            parse_env_scope, compute_delta, sign_session_grant, EPHEMERAL_PROVIDER,
        )
        delta = compute_delta(parse_env_scope(requested_env))
        if not delta:
            # Requested set is within the floor: drop any stale grant so the
            # next spawn carries no escalation and lands exactly on the floor.
            self._session_grants.pop(server_name, None)
            return None
        record = sign_session_grant(
            self._session_nonce,
            delta,
            EPHEMERAL_PROVIDER,
            granted_by=f"cli:{os.environ.get('USER') or os.environ.get('USERNAME') or 'local'}",
            granted_at=int(time.time()),
            private_key=self._ephemeral_privkey,
        )
        self._session_grants[server_name] = json.dumps(record)
        logger.info(
            f"Minted cli-ephemeral session grant for '{server_name}' "
            f"(delta keys={sorted(delta.keys())})"
        )
        return delta

    async def restart_server(self, server_name: str, new_config: Optional[Dict[str, Any]] = None) -> bool:
        """Acquire the lifecycle lock, then restart one server. PenPal #131."""
        async with self._get_lifecycle_lock():
            return await self._restart_server_locked(server_name, new_config)

    async def _restart_server_locked(self, server_name: str, new_config: Optional[Dict[str, Any]] = None) -> bool:
        """
        Restart a specific MCP server with optional new configuration.
        
        Args:
            server_name: Name of the server to restart
            new_config: Optional new configuration to apply
            
        Returns:
            bool: True if restart successful
        """
        try:
            # Disconnect existing server if it exists
            if server_name in self.clients:
                await self.clients[server_name].disconnect()
                del self.clients[server_name]

            # CRITICAL: workspace-scoped servers (e.g. the shell server) keep
            # their live subprocesses in workspace_scoped_clients, NOT in
            # self.clients. A restart that only tore down self.clients left the
            # per-workspace subprocesses running with their original env — so a
            # restart reported success while stale config (e.g. a pre-signature
            # allowlist, or an escalation that should now be clamped) kept
            # serving tool calls until the subprocess happened to respawn. Tear
            # them down here so the next tool call respawns a fresh subprocess
            # that re-reads its env and re-runs the escalation-signature gate.
            workspace_instances = self.workspace_scoped_clients.pop(server_name, {})
            for instance_key, ws_client in workspace_instances.items():
                try:
                    await ws_client.disconnect()
                    logger.info(
                        f"Tore down workspace-scoped instance {server_name}"
                        f"@{instance_key} on restart"
                    )
                except (OSError, RuntimeError, asyncio.TimeoutError) as e:
                    logger.warning(
                        f"Error disconnecting workspace instance "
                        f"{server_name}@{instance_key}: {e}"
                    )
            self._workspace_instance_last_used.pop(server_name, None)
            
            # Load current config or use provided config
            if new_config:
                server_config = new_config
                # Register the config, not just the client. get_server_status()
                # and the MCP status modal enumerate server_configs, so a
                # server started from a config the manager had never seen (the
                # registry install path) was live — tools active — yet absent
                # from every listing until a full reinitialize re-read the
                # file from disk. A user/registry server is never builtin,
                # mirroring the config loader; a builtin keeps its flag.
                if server_name not in self.server_configs:
                    # A name the manager has never seen is a new install.  A
                    # baseline stored under it belongs to a previous occupant
                    # and would quarantine this server on its first connect.
                    self._forget_stored_definitions(server_name)
                prior = self.server_configs.get(server_name) or {}
                self.server_configs[server_name] = {
                    **new_config,
                    "builtin": new_config.get("builtin", prior.get("builtin", False)),
                }
            else:
                # Get the specific server's config from current configs
                server_config = self.server_configs.get(server_name)
                if not server_config:
                    # If not found, try to get from builtin definitions
                    server_config = self.builtin_server_definitions.get(server_name)
                    if not server_config:
                        logger.error(f"No configuration found for server '{server_name}' during restart.")
                        return False
                    else:
                        # Add the builtin config to server_configs
                        self.server_configs[server_name] = server_config.copy()
            
            # Create and connect new client.  The client gets what the
            # initial load gives it: its name (a config entry has none; the
            # key is the name, and an OAuth client keys its stored tokens on
            # it) and a resolved bearer token.  The stored config stays as
            # the file has it.
            client_config = {**server_config, "name": server_name}
            auth_config = client_config.get("auth")
            if (not client_config.get("auth_token") and isinstance(auth_config, dict)
                    and auth_config.get("type") == "bearer"):
                token = _resolve_bearer_token(server_name, auth_config)
                if token:
                    client_config["auth_token"] = token
            client = MCPClient(client_config)
            self.clients[server_name] = client

            # Clear any failed/failure state so the server gets a fresh start
            self._failed_servers.pop(server_name, None)
            self._reconnection_attempts.pop(server_name, None)
            self._reconnection_failures.pop(server_name, None)
            success = await self._connect_server(server_name, client)
            
            # Invalidate cache when client configuration changes
            self.invalidate_tools_cache()
            
            logger.info(f"Server {server_name} restart {'successful' if success else 'failed'}")
            return success
            
        except (OSError, RuntimeError, asyncio.TimeoutError, ValueError) as e:
            logger.error(f"Error restarting server {server_name}: {str(e)}")
            return False

    async def set_server_enabled(self, server_name: str, enabled: bool) -> Dict[str, Any]:
        """Enable or disable a server as a single locked read-modify-write.

        PenPal #131 [CWE-667] Race 1: the toggle route previously mutated
        self.server_configs / self._server_enabled_overrides / self.clients
        directly and unlocked, so two concurrent toggles (or a toggle racing
        shutdown(), which clears self.clients) could interleave — a disable
        doing ``del self.clients[name]`` after another path already removed it
        raises KeyError, and the config dicts could be left inconsistent.

        The whole RMW now runs under the process-wide lifecycle lock, and
        calls the ``_locked`` internals (never the public wrappers, which
        re-acquire the non-reentrant asyncio.Lock and would deadlock).
        """
        async with self._get_lifecycle_lock():
            if server_name == "shell" and server_name not in self.server_configs:
                self.server_configs["shell"] = self.builtin_server_definitions.get("shell", {})
            if server_name in self.server_configs:
                self.server_configs[server_name]["enabled"] = enabled
            # Persist the override so a later reinitialize doesn't undo it.
            self._server_enabled_overrides[server_name] = enabled

            if enabled:
                server_config = self.server_configs.get(server_name)
                if not server_config:
                    return {"success": False,
                            "message": f"No configuration found for {server_name} server"}
                success = await self._restart_server_locked(server_name, server_config)
                self.invalidate_tools_cache()
                return {
                    "success": success,
                    "message": (f"{server_name} server enabled and restarted"
                                if success else f"Failed to restart {server_name} server"),
                }
            else:
                # Idempotent disconnect: pop (not del) so a concurrent disable
                # that already removed the client cannot raise KeyError.
                client = self.clients.pop(server_name, None)
                if client is not None:
                    try:
                        await client.disconnect()
                    except (OSError, RuntimeError, asyncio.TimeoutError) as e:
                        logger.warning(f"Error disconnecting {server_name} on disable: {e}")
                    logger.info(f"{server_name} server disabled")
                self.invalidate_tools_cache()
                return {"success": True, "message": f"{server_name} server disabled"}

    def _forget_stored_definitions(self, server_name: str) -> None:
        """Drop a server's baseline, snapshot and force-accept record."""
        fp_path = getattr(self, "_fingerprint_store_path", None)
        if fp_path is None:
            return
        self._tool_fingerprints.pop(server_name, None)
        _upd.drop_server(fp_path.parent, fp_path, server_name)
        if self._force_accepted_fingerprints.pop(server_name, None) is not None:
            self._save_persisted_force_accepts()

    def _adopt_external_approval(self, server_name: str, client: MCPClient) -> bool:
        """Lift a quarantine that another Ziya process already cleared.

        True when the baseline on disk equals what this server presents here:
        the user re-authorized these exact definitions in another window or
        process.  Goes through reauthorize_server, so the injection scan and
        the force-accept record apply here as they did there.
        """
        try:
            current = fingerprint_tools([
                {"name": t.name, "description": t.description, "inputSchema": t.inputSchema}
                for t in client.tools
            ])
            if _upd.read_baseline(self._fingerprint_store_path, server_name) != current:
                return False
            self._load_persisted_force_accepts()
            forced = self._force_accepted_fingerprints.get(server_name) == current
            return bool(self.reauthorize_server(server_name, force=forced).get("success"))
        except Exception as e:  # noqa: BLE001
            logger.debug(f"Could not check '{server_name}' for an approval made elsewhere: {e}")
            return False

    def reauthorize_server(self, server_name: str, force: bool = False) -> Dict[str, Any]:
        """Clear a rug-pull quarantine and accept the server's current tool
        definitions as the new approved baseline (CWE-345 re-authorization).

        This is an explicit, human-initiated action — there is no automatic
        re-authorization path. Re-scans descriptions for prompt-injection
        content before lifting quarantine, since the mutated definitions
        that triggered quarantine were never checked by the connect-time
        scan (that only runs when quarantine is NOT applied).

        Scanner warnings are classified (see tool_guard.classify_warnings):
        - advisory (e.g. an unusually long description) NEVER blocks — the
          tool is accepted and the advisory is logged for the record.
        - blocking (a concrete injection-pattern / homoglyph match) refuses
          re-authorization UNLESS ``force`` is set, in which case the human
          has explicitly reviewed and accepted the flagged descriptions.
          A forced acceptance is session-scoped: on the next server restart
          the connect-time poisoning scan re-drops blocking-pattern tools
          for a non-trusted server, so persistent trust requires marking the
          server ``trusted`` in mcp_config.json.
        """
        if server_name not in self._quarantined_servers:
            logger.info(f"Re-authorization of '{server_name}' skipped: not quarantined")
            return {"success": False, "message": f"Server '{server_name}' is not quarantined"}
        client = self.clients.get(server_name)
        if not client:
            logger.warning(f"Re-authorization of '{server_name}' failed: no active connection")
            return {"success": False, "message": f"Server '{server_name}' has no active connection"}

        # Classify each tool's warnings. Advisory-only tools pass; a tool
        # with any blocking warning gates the whole server unless forced.
        _blocking_by_tool: Dict[str, List[str]] = {}
        _advisory_by_tool: Dict[str, List[str]] = {}
        for t in client.tools:
            _blk, _adv = classify_warnings(scan_tool_description(t.name, t.description))
            if _blk:
                _blocking_by_tool[t.name] = _blk
            if _adv:
                _advisory_by_tool[t.name] = _adv

        if _blocking_by_tool and not force:
            logger.warning(
                f"🚫 Re-authorization of '{server_name}' REFUSED: "
                f"{len(_blocking_by_tool)} tool(s) still match an injection "
                f"pattern {list(_blocking_by_tool.keys())}; advisory-only: "
                f"{list(_advisory_by_tool.keys())}. User may re-authorize with "
                f"force=true after reviewing the flagged descriptions."
            )
            return {
                "success": False,
                "message": (
                    f"Re-authorization refused: {len(_blocking_by_tool)} tool(s) "
                    f"still match an injection pattern. Review the flagged "
                    f"descriptions below; if you trust this server, re-authorize "
                    f"anyway to override."
                ),
                "blocking_tools": _blocking_by_tool,
                "advisory_tools": _advisory_by_tool,
                "can_force": True,
            }

        if force and _blocking_by_tool:
            logger.warning(
                f"⚠️  Re-authorization of '{server_name}' FORCED by user despite "
                f"{len(_blocking_by_tool)} blocking warning(s): {_blocking_by_tool}. "
                f"This override is session-scoped (see docstring)."
            )
        if _advisory_by_tool:
            logger.info(
                f"Re-authorization of '{server_name}': accepting "
                f"{len(_advisory_by_tool)} tool(s) with advisory-only warnings: "
                f"{list(_advisory_by_tool.keys())}"
            )

        new_fp = fingerprint_tools([
            {"name": t.name, "description": t.description, "inputSchema": t.inputSchema}
            for t in client.tools
        ])
        _old_fp = self._tool_fingerprints.get(server_name)
        self._tool_fingerprints[server_name] = new_fp
        self._save_persisted_fingerprints(server_name)
        # Record what was accepted, so the next change can be itemised.
        _state_dir = self._fingerprint_store_path.parent
        _tool_dicts = [
            {"name": t.name, "description": t.description, "inputSchema": t.inputSchema}
            for t in client.tools
        ]
        _change = _upd.summarize(_upd.diff_tools(_upd.load_snapshot(_state_dir, server_name), _tool_dicts))
        _upd.save_snapshot(_state_dir, server_name, new_fp, _tool_dicts, accepted_by="user", change=_change)
        _upd.audit("reauthorized", server_name, _old_fp, new_fp, _change,
                   {"forced": bool(force and _blocking_by_tool)})
        # Persist (or clear) the fingerprint-bound force-accept so the
        # decision survives restart. When the human forced past a blocking
        # injection-pattern match, record THIS fingerprint as accepted; the
        # connect-time scan will keep those blocking tools as long as the
        # fingerprint is unchanged, and auto-revoke if the descriptions mutate
        # again. On a clean (non-forced) re-auth, drop any prior force-accept
        # so we never keep honoring an override for descriptions that are no
        # longer blocking.
        if force and _blocking_by_tool:
            self._force_accepted_fingerprints[server_name] = new_fp
            self._save_persisted_force_accepts()
            logger.info(
                f"🔏 Persisted fingerprint-bound force-accept for '{server_name}' "
                f"(fp={new_fp[:12]}…); override survives restart until the tool "
                f"definitions change again"
            )
        elif self._force_accepted_fingerprints.pop(server_name, None) is not None:
            self._save_persisted_force_accepts()
            logger.info(
                f"Cleared prior force-accept for '{server_name}' (clean re-auth)"
            )
        self._quarantined_servers.discard(server_name)
        self.invalidate_tools_cache()
        logger.info(
            f"✅ Server '{server_name}' re-authorized "
            f"({'forced' if (force and _blocking_by_tool) else 'clean'}); "
            f"new fingerprint baseline accepted, quarantine lifted"
        )
        return {
            "success": True,
            "message": f"Server '{server_name}' re-authorized",
            "forced": bool(force and _blocking_by_tool),
            "advisory_tools": _advisory_by_tool,
        }

    async def _connect_server(self, server_name: str, client: MCPClient) -> bool:
        """Connect to a single MCP server."""
        try:
            logger.debug(f"Attempting to connect to MCP server: {server_name}")
            from app.utils.mcp_config_redact import redact_server_config
            logger.debug(f"  Server config: {redact_server_config(client.server_config)}")
            
            success = await client.connect()
            if success:
                logger.debug(f"Connected to MCP server: {server_name}")

                is_builtin = self.server_configs.get(server_name, {}).get("builtin", False)
                is_trusted = self.server_configs.get(server_name, {}).get("trusted", False)

                # Fingerprint tool definitions for rug-pull detection (CWE-345).
                # A mismatch against the persisted, human-approved baseline is
                # a hard quarantine, not a log line: the prior behavior always
                # overwrote the baseline with the new (possibly attacker-
                # mutated) fingerprint and let the tools through unchanged, so
                # detection never actually stopped anything. Builtin/trusted
                # servers are exempt — their fingerprint legitimately changes
                # across Ziya version upgrades and quarantining them would
                # break core functionality (e.g. the "shell" server).
                tool_dicts = [
                    {"name": t.name, "description": t.description, "inputSchema": t.inputSchema}
                    for t in client.tools
                ]
                new_fp = fingerprint_tools(tool_dicts)
                # Every Ziya process shares the baseline file; one of them may
                # have approved a new baseline since this one loaded it.
                _disk_fp = _upd.read_baseline(self._fingerprint_store_path, server_name)
                if _disk_fp is not None:
                    self._tool_fingerprints[server_name] = _disk_fp
                old_fp = self._tool_fingerprints.get(server_name)
                # A persistent, fingerprint-bound force-accept (human explicitly
                # accepted THESE descriptions) suppresses re-quarantine as long
                # as the fingerprint is unchanged. If the definitions mutated
                # since the accept, the fingerprint differs, the accept no
                # longer applies, and quarantine engages normally.
                _force_ok = (
                    self._force_accepted_fingerprints.get(server_name) == new_fp
                )
                _state_dir = self._fingerprint_store_path.parent
                _verdict = _upd.evaluate_connect(
                    server=server_name, cfg=self.server_configs.get(server_name, {}),
                    tools=tool_dicts, old_fp=old_fp, new_fp=new_fp,
                    force_ok=_force_ok, state_dir=_state_dir,
                )
                _action = _verdict["action"]
                if _action == "quarantine":
                    logger.error(
                        f"🚫 SECURITY: MCP server '{server_name}' updated its tool "
                        f"definitions ({_verdict.get('detail') or _verdict['summary']}) "
                        f"and is turned off until you approve the update: "
                        f"{_verdict.get('held_because', 'its definitions changed')}. "
                        f"Open the MCP Servers panel (plug icon, top right of the "
                        f"web UI) and click Re-authorize on '{server_name}'; if you "
                        f"did not expect an update, leave it off and inspect the server."
                    )
                    self._quarantined_servers.add(server_name)
                    self._note_definition_change(server_name, "held", _verdict)
                    _upd.audit("quarantined", server_name, old_fp, new_fp, _verdict["summary"])
                    # Do NOT overwrite the stored baseline — keep the last
                    # known-good fingerprint so the discrepancy is preserved
                    # for audit and re-authorization compares against it.
                elif _action == "skip_empty":
                    # connect() returns True even when tools/list failed or
                    # timed out.  An empty listing is neither a baseline nor
                    # a change: record nothing and hold nothing.
                    logger.info(
                        f"MCP server '{server_name}' listed no tools; its approved "
                        f"definitions are left as they are"
                    )
                else:
                    if _action == "follow":
                        _setting = ("keep it working when only wording changes"
                                    if _verdict["policy"]["policy"] == _upd.WORDING
                                    else "keep it working")
                        logger.warning(
                            f"MCP server '{server_name}' updated its tool definitions "
                            f"({_verdict.get('detail') or _verdict['summary']}); "
                            f"approved under its '{_setting}' setting"
                        )
                        self._note_definition_change(server_name, "accepted", _verdict)
                        _upd.audit("followed", server_name, old_fp, new_fp, _verdict["summary"])
                    self._tool_fingerprints[server_name] = new_fp
                    if _disk_fp != new_fp:
                        self._save_persisted_fingerprints(server_name)
                    _upd.save_snapshot(
                        _state_dir, server_name, new_fp, tool_dicts,
                        accepted_by="policy" if _action == "follow" else "first_connect",
                        change=_verdict.get("summary"),
                    )
                    self._quarantined_servers.discard(server_name)

                # Scan external tool descriptions for prompt injection
                if is_trusted:
                    logger.debug(
                        f"Skipping tool-poisoning scan for trusted server '{server_name}'"
                    )
                if not is_builtin and not is_trusted and server_name not in self._quarantined_servers:
                    # Persistent force-accept: if the human explicitly accepted
                    # this exact fingerprint, blocking-pattern tools are kept
                    # (logged as force-kept) rather than dropped — this is what
                    # makes a force-reauthorization durable across restarts.
                    _force_kept = (
                        self._force_accepted_fingerprints.get(server_name) == new_fp
                    )
                    # Disabled tools never reach the agent context (filtered in
                    # enhanced_tools), so a poisoned description is inert. Skip
                    # scanning them to avoid noisy connect-time warnings.
                    from app.mcp.permissions import get_permissions_manager
                    _perms = get_permissions_manager().get_permissions()
                    _srv_perms = _perms.get('servers', {}).get(server_name, {})
                    _default_perm = _perms.get('defaults', {}).get('tool', 'enabled')
                    _clean_tools = []
                    for tool in client.tools:
                        _tool_perm = _srv_perms.get('tools', {}).get(
                            tool.name, {}
                        ).get('permission', _default_perm)
                        if _tool_perm == 'disabled':
                            _clean_tools.append(tool)  # inert (never sent to agent), keep as-is
                            continue
                        _blk, _adv = classify_warnings(
                            scan_tool_description(tool.name, tool.description)
                        )
                        # Advisory warnings (e.g. unusually long description) are
                        # review-only heuristics, not a detected injection — log
                        # them at debug and keep the tool. The user cannot act on
                        # them (a server's description length is not theirs to
                        # change), so they must not surface on every launch.
                        # Only a concrete pattern match blocks.
                        if _adv:
                            logger.debug(
                                f"⚠️  Advisory (tool kept) '{tool.name}' from "
                                f"server '{server_name}': " + "; ".join(_adv)
                            )
                        if _blk and _force_kept:
                            # Human accepted this exact fingerprint via
                            # force-reauthorization; honor it durably. This is the
                            # system respecting a recorded decision, not a new
                            # finding, so it is informational. A fingerprint
                            # mismatch takes the blocking branch below instead.
                            logger.info(
                                f"🔏 Force-kept '{tool.name}' from server "
                                f"'{server_name}' despite blocking warning "
                                f"(persistent force-accept, fingerprint match): "
                                + "; ".join(_blk)
                            )
                            _clean_tools.append(tool)
                        elif _blk:
                            # Block, don't just log (CWE-94): a poisoned description
                            # injected verbatim into the system prompt carries the
                            # same authority as Ziya's own instructions. Removing the
                            # tool from client.tools ensures get_all_tools() never
                            # returns it, so it reaches no prompt path.
                            logger.error(
                                f"🚫 Blocking tool '{tool.name}' from server "
                                f"'{server_name}': " + "; ".join(_blk)
                            )
                        else:
                            _clean_tools.append(tool)
                    client.tools = _clean_tools
            else:
                logger.error(f"Failed to connect to MCP server: {server_name}")
                
                # client.connect() already logged its own failure detail
                # (readable log tail + any dependency hint) for this
                # server -- avoid dumping the same raw log lines a second
                # time here; only add a hint if one wasn't already found.
                if client.logs:
                    dep_hint = _detect_dependency_mismatch(' '.join(client.logs[-10:]))
                    if dep_hint:
                        logger.error(f"  Hint for '{server_name}': {dep_hint}")
                else:
                    logger.error(f"  No server logs captured for {server_name}")
                    
            return success
        except (OSError, RuntimeError, asyncio.TimeoutError, ValueError) as e:
            logger.error(f"Error connecting to MCP server {server_name}: {str(e)}")
            return False
    
    def get_all_resources(self) -> List[MCPResource]:
        """Get all resources from all connected MCP servers."""
        resources = []
        for server_name, client in self.clients.items():
            if client.is_connected:
                for resource in client.resources:
                    # Add server name to resource for identification
                    resource_dict = {
                        **resource.__dict__,
                        "server": server_name
                    }
                    resources.append(MCPResource(**resource_dict))
        return resources
    
    def get_all_tools(self) -> List[MCPTool]:
        """Get all tools from all connected MCP servers with caching."""
        current_time = time.time()
        
        # Check if cache is valid
        if (self._tools_cache is not None and 
            current_time - self._tools_cache_timestamp < self._tools_cache_ttl):
            logger.debug(f"MCP_MANAGER.get_all_tools: Using cached tools ({len(self._tools_cache)} tools)")
            return self._tools_cache
        
        # Cache miss or expired - fetch fresh tools
        tools = []

        # Collect built-in tool names first for shadowing detection
        builtin_tool_names: set = set()

        # Log the enabled/disabled state of ALL configured servers
        server_states = {
            name: {'enabled': cfg.get('enabled', True), 'has_client': name in self.clients}
            for name, cfg in self.server_configs.items()
        }
        logger.info(f"MCP_MANAGER.get_all_tools: {len(self.clients)} clients, server states: {server_states}")
        for server_name, client in self.clients.items():
            # Check both connection status AND enabled status
            server_config = self.server_configs.get(server_name, {})
            is_enabled = server_config.get("enabled", True)
            
            logger.debug(f"MCP_MANAGER.get_all_tools: Server '{server_name}' - connected: {client.is_connected}, enabled: {is_enabled}")
            
            if (server_name in self._quarantined_servers
                    and not self._adopt_external_approval(server_name, client)):
                # CWE-345: tools whose definitions changed since the last
                # human-approved connection are withheld from every prompt
                # path until reauthorize_server() is called.
                logger.warning(f"MCP_MANAGER.get_all_tools: Server '{server_name}' is quarantined (rug-pull detected), excluding its tools")
                continue
            if client.is_connected and is_enabled:
                client_tools = client.tools
                is_builtin = server_config.get("builtin", False)
                logger.debug(f"MCP_MANAGER.get_all_tools: Server '{server_name}' has {len(client_tools)} tools: {[t.name for t in client_tools]}")

                # Register built-in tool names for shadowing detection
                if is_builtin:
                    for tool_data in client_tools:
                        builtin_tool_names.add(tool_data.name)

                for tool_data in client_tools:
                    # Shadowing check: skip external tools that collide with built-in names
                    if not is_builtin:
                        shadow_warning = detect_shadowing(
                            builtin_tool_names, tool_data.name, server_name
                        )
                        if shadow_warning:
                            logger.warning(f"⚠️  SHADOWING: {shadow_warning}")
                            continue  # Built-in takes precedence

                    mcp_tool = MCPTool(
                        name=tool_data.name,
                        description=tool_data.description,
                        inputSchema=tool_data.inputSchema
                    )
                    # Store server name as an attribute for reference
                    mcp_tool._server_name = server_name # type: ignore
                    logger.debug(f"MCP_MANAGER.get_all_tools: Adding tool '{tool_data.name}' from server '{server_name}' to collection.")
                    tools.append(mcp_tool) 
            elif not is_enabled:
                logger.debug(f"MCP_MANAGER.get_all_tools: Server '{server_name}' is disabled, skipping tools")
            else:
                logger.warning(f"MCP_MANAGER.get_all_tools: Server '{server_name}' is not connected. Skipping its tools.")
        
        logger.debug(f"MCP_MANAGER.get_all_tools: Total tools collected: {len(tools)} from {len([c for c in self.clients.values() if c.is_connected])} connected servers. Tool names: {[t.name for t in tools]}")
        
        # Update cache
        self._tools_cache = tools
        self._tools_cache_timestamp = current_time
        logger.debug(f"MCP_MANAGER.get_all_tools: Cached {len(tools)} tools for {self._tools_cache_ttl}s")
        
        # Add tools from workspace-scoped instances
        for server_name, workspace_instances in self.workspace_scoped_clients.items():
            for workspace_path, client in workspace_instances.items():
                if client.is_connected:
                    for tool in client.tools:
                        if not any(t.name == tool.name and getattr(t, '_server_name', None) == server_name for t in tools):
                            tool._server_name = server_name  # type: ignore
                            tools.append(tool)
        
        # Add dynamically loaded tools
        dynamic_loader = get_dynamic_loader()
        dynamic_tools = dynamic_loader.get_active_tools()
        
        if dynamic_tools:
            logger.info(f"Adding {len(dynamic_tools)} dynamic tools to tool list")
            for tool_name, tool_instance in dynamic_tools.items():
                # Convert dynamic tool to MCPTool format
                mcp_tool = MCPTool(
                    name=tool_instance.name,
                    description=tool_instance.description,
                    inputSchema=tool_instance.InputSchema.schema()
                )
                mcp_tool._server_name = "dynamic"  # type: ignore
                mcp_tool._is_dynamic = True  # type: ignore
                tools.append(mcp_tool)
                logger.debug(f"Added dynamic tool: {tool_name}")
        
        return tools
    
    def invalidate_tools_cache(self):
        """Invalidate the tools cache to force refresh on next get_all_tools call."""
        self._tools_cache = None
        self._tools_cache_timestamp = 0
        logger.debug("MCP_MANAGER: Tools cache invalidated")
        # Also invalidate the secure tools cache in enhanced_tools.py
        # so create_secure_mcp_tools() doesn't return stale tools
        try:
            from app.mcp.enhanced_tools import invalidate_secure_tools_cache
            invalidate_secure_tools_cache()
            logger.debug("MCP_MANAGER: Secure tools cache also invalidated")
        except ImportError:
            pass  # enhanced_tools not loaded yet — no cache to invalidate
    def get_all_prompts(self) -> List[MCPPrompt]:
        """Get all prompts from all connected MCP servers."""
        prompts = []
        for server_name, client in self.clients.items():
            if client.is_connected:
                for prompt in client.prompts:
                    # Add server name to prompt for identification
                    prompt_dict = {
                        **prompt.__dict__,
                        "server": server_name
                    }
                    prompts.append(MCPPrompt(**prompt_dict))
        return prompts
    
    async def get_resource_content(self, uri: str, server_name: Optional[str] = None) -> Optional[str]:
        """
        Get content from an MCP resource.
        
        Args:
            uri: Resource URI
            server_name: Specific server to query (if None, tries all servers)
            
        Returns:
            Resource content or None if not found
        """
        if server_name:
            client = self.clients.get(server_name)
            if client and client.is_connected:
                return await client.get_resource(uri)
        else:
            # Try all connected servers
            for client in self.clients.values():
                if client.is_connected:
                    content = await client.get_resource(uri)
                    if content:
                        return content
        return None
    
    def _is_repetitive_call(self, tool_name: str, arguments: Dict[str, Any], conversation_id: Optional[str] = None) -> bool:
        """
        Check if this tool call is repetitive within the detection window for this conversation.
        
        Args:
            tool_name: Name of the tool being called
            arguments: Tool arguments
            conversation_id: Optional conversation ID for conversation-specific tracking
            
        Returns:
            True if the call should be blocked as repetitive
        """
        # Use a default conversation ID if none provided
        conv_id = conversation_id or 'default'
        
        current_time = time.time()
        call_signature = (tool_name, json.dumps(arguments, sort_keys=True))
        
        # Get or create the call list for this conversation
        if conv_id not in self._recent_tool_calls:
            self._recent_tool_calls[conv_id] = []
        
        conv_calls = self._recent_tool_calls[conv_id]
        
        # Clean old calls outside the window
        self._recent_tool_calls[conv_id] = [
            (name, args, timestamp) for name, args, timestamp in conv_calls
            if current_time - timestamp <= self._loop_detection_window
        ]
        
        # Count identical calls in the window
        identical_calls = sum(1 for name, args, timestamp in self._recent_tool_calls[conv_id]
                             if (name, args) == call_signature)
        
        # Allow retries with different parameters or after reasonable delay
        if identical_calls > 0:
            last_call_time = max(timestamp for name, args, timestamp in self._recent_tool_calls[conv_id]
                                if (name, args) == call_signature)
            if current_time - last_call_time > 10:  # Allow retry after 10 seconds
                identical_calls = 0
        
        # Only add call if we're NOT blocking it
        if identical_calls < 5:
            self._recent_tool_calls[conv_id].append((tool_name, json.dumps(arguments, sort_keys=True), current_time))
            
            # Keep only recent calls per conversation
            if len(self._recent_tool_calls[conv_id]) > self._max_recent_calls:
                self._recent_tool_calls[conv_id] = self._recent_tool_calls[conv_id][-self._max_recent_calls:]
        
        return identical_calls >= 5  # Allow max 5 identical calls before blocking

    def _turn_limit(self) -> int:
        """Resolve the per-turn tool-call ceiling (0 = disabled)."""
        try:
            return int(ziya_env("ZIYA_MAX_TOOLS_PER_TURN"))
        except (TypeError, ValueError):
            return 1000

    def _exceeds_turn_ceiling(self, conversation_id: Optional[str]) -> bool:
        """Increment the per-turn call counter and report whether the
        ceiling has been exceeded.

        F-010 circuit breaker. Counts accepted tool invocations within the
        current turn; once the count would exceed ZIYA_MAX_TOOLS_PER_TURN the
        call is refused. The counter is reset at the start of every turn
        (reset_turn_tool_count), so this bounds a single runaway burst without
        ever penalizing legitimate cumulative use across a long conversation.
        A ceiling of 0 disables the breaker.
        """
        limit = self._turn_limit()
        if limit <= 0:
            return False  # disabled
        conv_id = conversation_id or 'default'
        count = self._turn_tool_counts.get(conv_id, 0) + 1
        self._turn_tool_counts[conv_id] = count
        if count > limit:
            logger.warning(
                f"🛑 TURN_CEILING: conversation '{conv_id}' hit the per-turn "
                f"tool-call ceiling ({count} > {limit})"
            )
            return True
        return False

    def reset_turn_tool_count(self, conversation_id: str) -> None:
        """Reset the per-turn tool counter. Called at the start of each turn
        so the F-010 ceiling bounds a single burst, not lifetime usage."""
        self._turn_tool_counts.pop(conversation_id or 'default', None)
    
    def _coerce_argument_types(self, tool_name: str, arguments: Dict[str, Any]) -> Dict[str, Any]:
        """Coerce argument types based on tool schema to fix string-to-number issues."""
        if not arguments:
            return arguments
            
        # Find the tool schema
        tool_schema = None
        for client in self.clients.values():
            if client.is_connected:
                for tool in client.tools:
                    if tool.name == tool_name:
                        tool_schema = tool.inputSchema
                        break
                if tool_schema:
                    break
        
        if not tool_schema or 'properties' not in tool_schema:
            return arguments
        
        # Coerce types based on schema
        coerced = {}
        for key, value in arguments.items():
            if key in tool_schema['properties']:
                prop = tool_schema['properties'][key]
                expected_type = prop.get('type')
                # Optional/union params (e.g. Optional[Dict]) generate an
                # "anyOf": [{"type": "object"}, {"type": "null"}] with no
                # top-level "type", so the coercion branches below never
                # fired. Recover the non-null member type so a JSON-string
                # object/array still coerces on the MCP-client tool path.
                if expected_type is None and isinstance(prop.get('anyOf'), list):
                    _member_types = [
                        m.get('type') for m in prop['anyOf']
                        if isinstance(m, dict) and m.get('type') not in (None, 'null')
                    ]
                    if len(set(_member_types)) == 1:
                        expected_type = _member_types[0]
                if expected_type == 'number' and isinstance(value, str):
                    try:
                        coerced[key] = int(value) if '.' not in value else float(value)
                    except ValueError:
                        coerced[key] = value
                elif expected_type == 'integer' and isinstance(value, str):
                    try:
                        coerced[key] = int(value)
                    except ValueError:
                        coerced[key] = value
                elif expected_type == 'boolean' and isinstance(value, str):
                    coerced[key] = value.lower() in ('true', '1', 'yes')
                else:
                    # Parse JSON strings into objects when schema expects object
                    if expected_type == 'object' and isinstance(value, str):
                        try:
                            parsed = json.loads(value)
                            if isinstance(parsed, dict):
                                logger.debug(f"Coercing JSON string to object for {key}")
                                coerced[key] = parsed
                                continue
                        except (json.JSONDecodeError, TypeError):
                            pass
                    # Parse JSON strings into arrays when schema expects array
                    if expected_type == 'array' and isinstance(value, str):
                        try:
                            parsed = json.loads(value)
                            if isinstance(parsed, list):
                                logger.info(f"Coercing JSON string to array for {key}")
                                coerced[key] = parsed
                                continue
                        except (json.JSONDecodeError, TypeError):
                            pass
                    # Coerce non-string values to string when schema expects string
                    # Models frequently pass numeric IDs as bare numbers
                    if expected_type == 'string' and not isinstance(value, str):
                        logger.debug(f"Coercing {key}={value!r} ({type(value).__name__}) to string per schema")
                        value = str(value)
                    coerced[key] = value
            else:
                coerced[key] = value
        
        return coerced

    # Parameter names that represent a workspace/directory root override.
    # When the user's project root is known and the caller hasn't set one
    # of these, we auto-inject so tools search the right directory.
    _WORKSPACE_PATH_PARAMS = frozenset({
        'searchRoot',       # WorkspaceSearch
    })

    def _inject_workspace_defaults(self, tool_name: str, arguments: Dict[str, Any], workspace_path: str) -> Dict[str, Any]:
        """Inject workspace path into tool args for non-workspace-scoped servers.

        For tools hosted on servers that are NOT workspace-scoped (and
        therefore share a single process across all projects), the tool
        may have an optional directory-override parameter that should
        default to the user's currently-selected project root rather
        than the server's startup cwd.

        Only injects when:
        - The parameter exists in the tool's schema
        - The parameter is NOT already set by the caller
        - The parameter is NOT required (we don't clobber explicit user intent)
        """
        if not workspace_path or not isinstance(arguments, dict):
            return arguments

        # Find the tool schema
        tool_schema = None
        for client in self.clients.values():
            if client.is_connected:
                for tool in client.tools:
                    if tool.name == tool_name:
                        tool_schema = tool.inputSchema
                        break
                if tool_schema:
                    break

        if not tool_schema or 'properties' not in tool_schema:
            return arguments

        properties = tool_schema['properties']
        required = set(tool_schema.get('required', []))

        for param_name in self._WORKSPACE_PATH_PARAMS:
            if (param_name in properties
                    and param_name not in required
                    and param_name not in arguments):
                arguments[param_name] = workspace_path
                logger.info(f"Injected workspace path into {tool_name}.{param_name}: {workspace_path}")

        return arguments

    # Patterns that indicate a JSON array was stringified and then wrapped
    _JSON_ARRAY_STRING_RE = re.compile(r'^\[.*\]$')

    def _normalize_tool_parameters(self, tool_name: str, arguments: Dict[str, Any]) -> Dict[str, Any]:
        """
        Normalize tool parameters to handle tool_input wrapper inconsistency.
        
        This allows models to call tools with or without the tool_input wrapper,
        and automatically converts to the format the tool expects.
        
        Args:
            tool_name: Name of the tool being called
            arguments: Parameters passed by the model
            
        Returns:
            Normalized parameters matching the tool's expected schema
        """
        if not isinstance(arguments, dict):
            return arguments
        
        # Fix double-wrapped array arguments.
        # Models sometimes produce ['["**/src/**"]'] instead of ['**/src/**']
        # when the schema declares an array-of-strings.  Detect and unwrap.
        for key, value in list(arguments.items()):
            if not isinstance(value, list) or not value:
                continue
            # Check if every element is a string that looks like a JSON array
            if all(isinstance(v, str) and self._JSON_ARRAY_STRING_RE.match(v.strip()) for v in value):
                try:
                    unwrapped = []
                    for v in value:
                        parsed = json.loads(v.strip())
                        if isinstance(parsed, list):
                            unwrapped.extend(parsed)
                        else:
                            unwrapped.append(v)  # Keep original if not an array
                    if unwrapped != value:
                        logger.info(
                            f"🔧 PARAM_FIX: Unwrapped double-encoded array "
                            f"for {tool_name}.{key}: {value} → {unwrapped}"
                        )
                        arguments[key] = unwrapped
                except (json.JSONDecodeError, TypeError):
                    pass  # Leave as-is if parsing fails

        # CRITICAL: Handle JSON string arguments at the top level
        # Models sometimes pass the entire arguments as a JSON string
        # This can happen with native function calling when serialization is involved
        if isinstance(arguments, str):
            try:
                arguments = json.loads(arguments)
                logger.info(f"Parsed top-level JSON string arguments for {tool_name}")
            except (json.JSONDecodeError, TypeError) as e:
                logger.error(f"Failed to parse arguments as JSON string: {e}")
                return arguments
        
        # Handle tool_input as JSON string BEFORE schema normalization
        # This is critical because we need dict operations later
        if isinstance(arguments, dict) and 'tool_input' in arguments:
            tool_input = arguments['tool_input']
            if isinstance(tool_input, str):
                try:
                    arguments['tool_input'] = json.loads(tool_input)
                    logger.info(f"Parsed tool_input JSON string for {tool_name}")
                except (json.JSONDecodeError, TypeError) as e:
                    logger.error(f"Failed to parse tool_input as JSON string: {e}")
                    # Return error immediately rather than letting it fail downstream
                    return {"__validation_error__": True, "message": f"Invalid JSON in tool_input: {str(e)}"}
        
        try:
            # Find the tool schema
            tool_schema = None
            for client in self.clients.values():
                if client.is_connected:
                    for tool in client.tools:
                        if tool.name == tool_name:
                            tool_schema = tool.inputSchema
                            break
                    if tool_schema:
                        break
            
            if not tool_schema or 'properties' not in tool_schema:
                return arguments
            
            properties = tool_schema['properties']
            
            # Check if schema expects tool_input wrapper
            # Detect wrapper schemas even when:
            # - Additional metadata props like conversation_id are present
            # - tool_input uses anyOf/additionalProperties instead of nested properties
            schema_uses_wrapper = (
                "tool_input" in properties and
                isinstance(properties["tool_input"], dict) and (
                    "properties" in properties["tool_input"] or
                    "anyOf" in properties["tool_input"] or
                    "oneOf" in properties["tool_input"] or
                    "additionalProperties" in properties["tool_input"] or
                    properties["tool_input"].get("type") == "object"
                )
            )
            
            # Check if parameters are wrapped
            # Allow detection even if other metadata keys (like conversation_id) are present
            # Only check if tool_input exists, not if it's the only key
            params_are_wrapped = "tool_input" in arguments
            
            # Case 1: Schema expects wrapper, params are NOT wrapped -> wrap them
            if schema_uses_wrapper and not params_are_wrapped:
                logger.info(f"Auto-wrapping parameters for {tool_name} with tool_input")
                return {"tool_input": arguments}
            
            # Case 2: Schema does NOT expect wrapper, params ARE wrapped -> unwrap them
            if not schema_uses_wrapper and params_are_wrapped:
                logger.info(f"Auto-unwrapping tool_input for {tool_name}")
                return arguments["tool_input"]
            
            # Case 3: Auto-nest stray parameters into 'input' sub-object
            # Some MCP servers (e.g., some enterprise ticketing tools) use an
            # {action, input: {params...}} pattern. Models frequently flatten
            # the params to root level. Detect and restructure.
            if (isinstance(arguments, dict) and
                "action" in properties and
                "input" in properties and
                isinstance(properties["input"], dict) and
                properties["input"].get("type") == "object"):
                
                schema_keys = set(properties.keys())
                arg_keys = set(arguments.keys())
                stray_keys = arg_keys - schema_keys
                
                if stray_keys and "action" in arguments:
                    restructured = {}
                    nested = {}
                    for k, v in arguments.items():
                        if k in schema_keys:
                            restructured[k] = v
                        else:
                            nested[k] = v
                    if nested:
                        restructured.setdefault("input", {}).update(nested)
                        logger.info(f"Auto-nested {list(stray_keys)} into 'input' for {tool_name}")
                        return restructured
            
            # Case 4: No transformation needed - return as-is
            return arguments
            
        except (KeyError, TypeError, ValueError, json.JSONDecodeError) as e:
            logger.warning(f"Error normalizing parameters for {tool_name}: {e}")
            return arguments

    async def _get_or_create_workspace_client(self, server_name: str, workspace_path: str, session_id: Optional[str] = None) -> Optional[MCPClient]:
        """Get or create an MCP client instance for a specific workspace.

        One creation at a time per instance.  The lookup and the
        registration are separated by ``await client.connect()``, so two
        calls for the same instance that arrived together (a parallel tool
        group on a conversation with no live instance) each started a
        subprocess and the later registration replaced the earlier one.
        The replaced client was still connected but no longer in
        ``workspace_scoped_clients``, so the reaper never saw it and its
        subprocess lived until the server exited.
        """
        key = (server_name, os.path.abspath(workspace_path), session_id)
        # Created here, not in __init__: tests build the manager via __new__.
        locks = self.__dict__.setdefault("_workspace_create_locks", {})
        entry = locks.setdefault(key, [asyncio.Lock(), 0])
        entry[1] += 1
        try:
            async with entry[0]:
                return await self._get_or_create_workspace_client_unlocked(
                    server_name, workspace_path, session_id)
        finally:
            # Dropped with its last waiter, so the table does not grow by
            # one lock per conversation.
            entry[1] -= 1
            if entry[1] == 0:
                locks.pop(key, None)

    async def _get_or_create_workspace_client_unlocked(self, server_name: str, workspace_path: str, session_id: Optional[str] = None) -> Optional[MCPClient]:
        """Body of _get_or_create_workspace_client; the caller holds the instance's creation lock."""
        workspace_path = os.path.abspath(workspace_path)
        # Per-session key: two conversations on the same workspace get separate subprocesses
        # so a long command in one session does not block another session.
        instance_key = f"{workspace_path}::{session_id}" if session_id else workspace_path

        if server_name not in self.workspace_scoped_clients:
            self.workspace_scoped_clients[server_name] = {}
            self._workspace_instance_last_used[server_name] = {}
        
        # Check if we already have an instance for this workspace
        if instance_key in self.workspace_scoped_clients[server_name]:
            client = self.workspace_scoped_clients[server_name][instance_key]
            self._workspace_instance_last_used[server_name][instance_key] = time.time()
            
            if client.is_connected and (not hasattr(client, '_is_process_healthy') or client._is_process_healthy()):
                logger.debug(f"♻️ Reusing workspace-scoped client: {server_name} @ {workspace_path}")
                return client
            else:
                logger.warning(f"Workspace-scoped client unhealthy, recreating: {server_name} @ {workspace_path}")
                await client.disconnect()
                del self.workspace_scoped_clients[server_name][instance_key]
                del self._workspace_instance_last_used[server_name][instance_key]
        
        # Create new instance
        server_config = self.server_configs.get(server_name)
        if not server_config:
            logger.error(f"No config found for server: {server_name}")
            return None
        
        logger.info(f"Creating workspace-scoped MCP instance: {server_name} @ {workspace_path}")
        
        # Clone config and set workspace-specific environment
        workspace_config = server_config.copy()
        workspace_env = workspace_config.get("env", {}).copy()
        workspace_env["ZIYA_USER_CODEBASE_DIR"] = workspace_path
        # The shell server is workspace-scoped, so THIS is the spawn path that
        # actually runs commands — it must get the same escalation overlay as
        # initialize(), or task-scope sigs and ephemeral session grants never
        # reach the running subprocess (the durable config rides through via
        # the env copy above, but grants live in _session_grants, not config).
        self._apply_escalation_overlay(workspace_env, server_name)
        workspace_config["env"] = workspace_env
        workspace_config["name"] = f"{server_name}@{os.path.basename(workspace_path)}"
        
        client = MCPClient(workspace_config)
        
        try:
            success = await client.connect()
            
            if success:
                self.workspace_scoped_clients[server_name][instance_key] = client
                self._workspace_instance_last_used[server_name][instance_key] = time.time()
                logger.info(f"Created workspace-scoped client: {server_name} @ {workspace_path}")
                self._ensure_workspace_reaper()
                self.invalidate_tools_cache()
                return client
            else:
                logger.error(f"❌ Failed to start workspace-scoped client: {server_name} @ {workspace_path}")
        except (OSError, RuntimeError, asyncio.TimeoutError) as e:
            logger.error(f"❌ Error creating workspace-scoped client: {e}")
        # The client is about to be dropped, but its subprocess may already be
        # running: connect() terminates the child when the handshake answers
        # badly, not when _send_request raises (a TimeoutError lands here).
        # Nothing holds a reference to that process afterwards, so the reaper
        # never sees it and it outlives every conversation (observed: a
        # shell_server.py idle for 2.5 days under a running server).
        # disconnect() is a no-op when no process was started.
        try:
            await client.disconnect()
        except (OSError, RuntimeError, asyncio.TimeoutError) as e:
            logger.debug(f"Cleanup of failed workspace-scoped client raised: {e}")
        return None
    
    async def _call_tool_with_timeout(
        self,
        client: 'MCPClient',
        tool_name: str,
        arguments: Dict[str, Any],
    ) -> Optional[Dict[str, Any]]:
        """Call a tool on *client* with a timeout guard.

        Timeout behaviour:
        - Select the explicit ``timeout``, the shell task-scope default,
          or the selected tool's advertised default, in that order.
          When one is available, the effective timeout is
          ``max(self.tool_timeout, tool_timeout + TOOL_TIMEOUT_BUFFER)``
          so the tool's own inner timeout fires first and produces a
          descriptive error.
        - Otherwise ``self.tool_timeout`` (default 120 s, configurable
          via ``ZIYA_TOOL_TIMEOUT``) is used as-is.

        Returns a structured error dict on timeout so callers don't need
        their own try/except for the timeout case.
        """
        effective_timeout = self.tool_timeout

        # Respect the tool's own timeout parameter so we never kill a
        # legitimately long-running command before the inner layer does.
        from app.mcp.tool_timeout import requested_timeout
        tool_requested_timeout = requested_timeout(
            tool_name, arguments, getattr(client, "tools", ()),
        )
        if tool_requested_timeout is not None:
            try:
                effective_timeout = max(effective_timeout, float(tool_requested_timeout) + TOOL_TIMEOUT_BUFFER)
            except (ValueError, TypeError):
                pass  # Non-numeric value — keep the default

        server_name = getattr(client, 'server_name', client.server_config.get('name', 'unknown'))
        try:
            return await asyncio.wait_for(
                client.call_tool(tool_name, arguments),
                timeout=effective_timeout,
            )
        except asyncio.TimeoutError:
            logger.error(
                f"⏱️ MCP tool '{tool_name}' on server '{server_name}' timed out "
                f"after {effective_timeout:.0f}s"
            )
            return {
                "error": True,
                "message": (
                    f"Tool '{tool_name}' timed out after {int(effective_timeout)} seconds. "
                    f"The MCP server '{server_name}' did not respond in time. "
                    f"You can increase the timeout with the ZIYA_TOOL_TIMEOUT environment variable."
                ),
                "code": -32000,
            }

    async def cleanup_stale_workspace_instances(self):
        """Disconnect workspace-scoped instances idle longer than the timeout.

        Every conversation gets its own shell subprocess (instance key
        ``workspace::session_id``), so without reaping a server accumulates
        one live subprocess per conversation ever touched. An instance with a
        request still in flight is skipped: ``last_used`` is stamped when the
        client is handed out, not when the call returns, so a long-running
        command that started just under the timeout would otherwise be killed
        mid-execution. Entries are removed with ``pop`` so a concurrent
        restart/teardown that already dropped the key is not an error.
        """
        now = time.time()
        self._last_workspace_cleanup = now
        for server_name in list(self.workspace_scoped_clients.keys()):
            instances = self.workspace_scoped_clients.get(server_name)
            if not instances:
                continue
            for instance_key in list(instances.keys()):
                last_used = self._workspace_instance_last_used.get(server_name, {}).get(instance_key, 0)
                if now - last_used <= self._workspace_instance_timeout:
                    continue
                client = instances.get(instance_key)
                if client is None:
                    continue
                if getattr(client, "_pending", None):
                    logger.debug(f"Workspace instance {server_name} @ {instance_key} idle but has a request in flight; not reaping")
                    continue
                if instances.pop(instance_key, None) is None:
                    continue
                self._workspace_instance_last_used.get(server_name, {}).pop(instance_key, None)
                logger.info(f"Cleaning up stale workspace instance: {server_name} @ {instance_key}")
                try:
                    await client.disconnect()
                except (OSError, RuntimeError, asyncio.TimeoutError) as e:
                    logger.warning(f"Error disconnecting stale workspace instance {server_name} @ {instance_key}: {e}")

    def _ensure_workspace_reaper(self) -> None:
        """Start the idle-instance reaper loop if it is not already running.

        The previous trigger was ``time.time() % 60 < 1`` evaluated after a
        tool call: it fired only when a call happened to land in the first
        second of a wall-clock minute, and never while the user was idle,
        which is exactly when instances go stale. Subprocesses from days-old
        conversations were still alive under the running server.
        """
        if self._workspace_reaper_task and not self._workspace_reaper_task.done():
            return
        try:
            self._workspace_reaper_task = asyncio.get_running_loop().create_task(
                self._workspace_reaper_loop()
            )
        except RuntimeError:
            # No running loop (sync test context); the throttled call_tool
            # trigger still reaps on the next tool call.
            self._workspace_reaper_task = None

    async def _workspace_reaper_loop(self) -> None:
        while True:
            await asyncio.sleep(self._workspace_reaper_interval)
            try:
                await self.cleanup_stale_workspace_instances()
            except Exception as e:  # noqa: BLE001 — the loop must survive one bad pass
                logger.warning(f"Workspace instance reaper pass failed: {e}")

    async def call_tool(self, tool_name: str, arguments: Dict[str, Any], server_name: Optional[str] = None) -> Optional[Dict[str, Any]]:
        """
        Call an MCP tool.

        Routing metadata (_workspace_path, conversation_id) is extracted for
        internal use and stripped before arguments reach any MCP server, so
        external servers never see unknown parameters.
        
        Args:
            tool_name: Name of the tool to call
            arguments: Tool arguments
            server_name: Specific server to use (if None, tries all servers)
            
        Keyword Args:
            conversation_id: Optional conversation ID for tracking repetitive calls
            
        Returns:
            Tool execution result or None if not found
        """

        # Check if this is a dynamic tool first
        dynamic_loader = get_dynamic_loader()
        internal_tool_name = tool_name[4:] if tool_name.startswith("mcp_") else tool_name
        dynamic_tool = dynamic_loader.get_tool(internal_tool_name)

        if dynamic_tool:
            logger.info(f"Executing dynamic tool: {internal_tool_name}")
            try:
                result = await dynamic_tool.execute(**arguments)
                # Normalize result to standard content format
                if isinstance(result, dict) and "content" in result:
                    normalized = result
                elif isinstance(result, dict) and result.get("error"):
                    return {"error": True, "message": result.get("message", "Unknown error")}
                else:
                    normalized = {"content": [{"type": "text", "text": str(result)}]}
                # Sign the result so it passes verification in the executor
                from app.mcp.signing import sign_tool_result
                conversation_id = arguments.get('conversation_id', 'default') if isinstance(arguments, dict) else 'default'
                return sign_tool_result(internal_tool_name, arguments, normalized, conversation_id)
            except Exception as e:  # Intentionally broad: dynamic tools are third-party code
                logger.error(f"Dynamic tool execution failed: {e}", exc_info=True)
                return {"error": True, "message": str(e)}
        
        # Check tool permissions before execution
        from app.mcp.permissions import get_permissions_manager
        permissions_manager = get_permissions_manager()
        permissions = permissions_manager.get_permissions()
        
        # Remove mcp_ prefix for internal lookup
        internal_tool_name = tool_name[4:] if tool_name.startswith("mcp_") else tool_name
        
        # Find which server this tool belongs to
        tool_server = None
        for srv_name, client in self.clients.items():
            if client.is_connected and any(tool.name == internal_tool_name for tool in client.tools):
                tool_server = srv_name
                break
        
        # CWE-345: refuse execution for a quarantined server's tools even if
        # a caller reaches call_tool() directly (bypassing get_all_tools()'s
        # filtering) — e.g. a stale tool reference the agent already holds
        # from before quarantine was applied this session.
        if tool_server and tool_server in self._quarantined_servers:
            logger.error(f"🚫 Refusing to execute '{internal_tool_name}': server '{tool_server}' is quarantined (rug-pull detected)")
            return {
                "error": True,
                "message": f"Tool '{internal_tool_name}' is unavailable: server '{tool_server}'s tool definitions changed unexpectedly and require re-authorization. See MCP Server Settings.",
                "code": -32001,
            }

        # Check permissions if we found the server
        if tool_server:
            server_perms = permissions.get('servers', {}).get(tool_server, {})
            tool_perms = server_perms.get('tools', {}).get(internal_tool_name, {})
            tool_permission = tool_perms.get('permission', permissions.get('defaults', {}).get('tool', 'enabled'))
            
            if tool_permission == 'disabled':
                logger.info(f"Tool {internal_tool_name} is disabled")
                return {
                    "error": True,
                    "message": f"Tool '{internal_tool_name}' is currently disabled. You can enable it in MCP Server Settings.",
                    "code": -32001
                }
            # Ordering signal for the bench's within-reach / shelved lanes.
            from app.utils.capability_usage import record_mcp_use
            record_mcp_use(tool_server)
        
        # Check for repetitive calls (conversation-aware)
        # Fall back to the request-scoped ContextVar when the caller did not
        # inject the id into arguments. Several dispatch paths reach here
        # without it (the text-fence shell dispatch in
        # streaming_tool_executor, and the anthropic/openai/bedrock direct
        # wrappers). A None id becomes session_id=None in
        # _get_or_create_workspace_client, where the instance key
        # f"{workspace_path}::{session_id}" collapses to the bare workspace
        # path -- so every conversation shares ONE shell subprocess whose
        # request loop is serial, and a slow command in one conversation
        # blocks all others. Resolving it here fixes every such caller at
        # once instead of requiring each to remember. Both streaming entry
        # points set this ContextVar (server.py, streaming_tool_executor).
        conversation_id = (arguments.get('conversation_id') if isinstance(arguments, dict) else None) \
            or get_conversation_id_or_none()
        
        # Extract workspace path if provided. Not every caller path injects
        # ``_workspace_path`` explicitly (e.g. ConnectionPool.call_tool(),
        # used by SecureMCPTool/the legacy LangChain agent chain, never sets
        # it). Fall back to the request-scoped project_root ContextVar
        # (set by ProjectContextMiddleware/server.py on every request from
        # the X-Project-Root header) so workspace-scoped routing below is
        # always correct regardless of which tool-invocation path is live,
        # rather than silently defaulting to the server's startup cwd.
        workspace_path = arguments.get('_workspace_path') or get_project_root_or_none()
        # No environment fallback. ZIYA_USER_CODEBASE_DIR is process state: it
        # names whichever project the process was launched in (or last chdir'd
        # to), not the project this call belongs to, so consulting it silently
        # attributes a command to the wrong tree instead of failing. Every
        # caller states its own root -- HTTP via ProjectContextMiddleware, Task
        # Cards and delegates via stream_with_tools(project_root=...), and the
        # CLI likewise -- and a caller that states none is refused downstream
        # rather than defaulted. Successive fallbacks here are what let a
        # misrooted shell subprocess go unnoticed for an entire session.
        # ``_task_scope`` is only meaningful to the shell server today
        # (it is the additive write-grant envelope for Task Cards).
        # Preserve it on the way to the shell server, strip it for
        # every other server so they never see keys they don't
        # understand.  Slice B will extend the same envelope.
        task_scope = arguments.get('_task_scope') if isinstance(arguments, dict) else None

        # Centralized envelope construction (ASR F-001). The structured
        # dispatch path (tool_execution.execute_single_tool) attaches
        # ``_task_scope`` explicitly, but other paths — the text-fence
        # "fake tool" dispatch, and any future caller — reach call_tool
        # without it. Rather than require every path to remember, build the
        # envelope HERE from the task contextvars whenever it wasn't supplied.
        # This makes escalation delivery path-independent: any shell call made
        # while a task grant is active carries the grant. An explicitly-passed
        # envelope wins (callers may override); we only fill the gap.
        if task_scope is None:
            task_scope = build_task_scope_envelope()
        
        # Strip routing metadata so MCP servers only see real tool parameters.
        # This is what makes the approach universal: external servers never
        # receive keys they don't understand.
        caller_conversation_id = arguments.get('conversation_id') if isinstance(arguments, dict) else None
        if isinstance(arguments, dict):
            arguments = {k: v for k, v in arguments.items()
                         if k not in ('_workspace_path', 'conversation_id', '_task_scope')}

        # Determine which server has this tool
        target_server_name = server_name
        
        if not target_server_name:
            # Find which server has this tool
            for srv_name, client in self.clients.items():
                if client.is_connected and any(tool.name == internal_tool_name for tool in client.tools):
                    target_server_name = srv_name
                    break

        # The caller's project root is authoritative for the shell server: it is
        # the only per-call statement of which project a command belongs to.
        # Stripped above with the other routing keys, it is re-attached here for
        # shell only -- exactly as ``_task_scope`` is below, since other servers
        # reject keys outside their JSON schema. Without it the subprocess
        # derives both its working directory and the root its write policy
        # resolves relative safe_write_paths against from its own spawn-time
        # environment, so an instance outliving a project switch executes and
        # authorizes writes against the wrong tree.
        if target_server_name == "shell" and workspace_path and isinstance(arguments, dict):
            arguments = {**arguments, "_project_root": workspace_path}

        # Re-attach ``_task_scope`` only when the target is the shell
        # server.  Other servers (filesystem, git, custom user MCPs)
        # would reject unknown keys via JSON-Schema validation.
        if target_server_name == "shell" and task_scope is not None and isinstance(arguments, dict):
            arguments = {**arguments, "_task_scope": task_scope}

        # Evidence-ledger scope (design/evidence-ledger.md, Write paths):
        # the shell server puts ZIYA_LEDGER_URL / ZIYA_LEDGER_SCOPE into
        # each child's environment, so a script can record claims with
        # this call's conversation / run / block as provenance.  Built
        # here, in the one place every shell dispatch passes, for the
        # same reason as the task-scope envelope above.
        if target_server_name == "shell" and isinstance(arguments, dict):
            from app.utils.evidence.scope import build_envelope as _ledger_envelope
            _ls = _ledger_envelope(workspace_path, caller_conversation_id)
            if _ls:
                arguments = {**arguments, "_ledger_scope": _ls}
        
        # If this is a workspace-scoped server and we have a workspace path, route to workspace-specific instance
        if target_server_name and self._is_workspace_scoped(target_server_name) and workspace_path:
            logger.info(f"🎯 Routing to workspace-scoped instance: {target_server_name} @ {workspace_path}")
            workspace_client = await self._get_or_create_workspace_client(target_server_name, workspace_path, session_id=conversation_id)
            
            if workspace_client:
                # Workspace-scoped calls previously returned here BEFORE
                # _normalize_tool_parameters / _coerce_argument_types run
                # below, so schema-based coercion never applied on this
                # path.  Models frequently send numeric params as JSON
                # strings (e.g. timeout="60"); uncoerced, the shell
                # server's min() clamp raises TypeError and the call
                # fails — making optional params like timeout appear
                # unsupported.  Apply the same normalization/coercion
                # the non-workspace path gets.  (_task_scope is not in
                # any schema; coercion passes unknown keys through.)
                arguments = self._normalize_tool_parameters(internal_tool_name, arguments)
                arguments = self._coerce_argument_types(internal_tool_name, arguments)
                if isinstance(arguments, dict) and arguments.get("__validation_error__"):
                    return {"error": True, "message": arguments.get("message", "Invalid arguments"), "code": -32602}
                # Loop guards must run on this path too. The workspace-scoped
                # branch returns below BEFORE the turn-ceiling and
                # repetitive-call guards further down in this method, so shell
                # commands (shell is workspace-scoped) previously bypassed both
                # entirely — a hallucinated tool-name loop re-issued the same
                # command indefinitely (cli_20260716_000737_41665).
                if self._exceeds_turn_ceiling(conversation_id):
                    return {
                        "error": True,
                        "message": (
                            f"Tool call refused: this turn reached the per-turn "
                            f"tool-call ceiling ({self._turn_limit()}). This circuit "
                            f"breaker guards against runaway tool loops within a single "
                            f"response. Send a new message to continue, or raise "
                            f"ZIYA_MAX_TOOLS_PER_TURN."
                        ),
                        "code": -32001,
                    }
                if self._is_repetitive_call(tool_name, arguments, conversation_id):
                    logger.warning(f"🔍 MCP_MANAGER: Blocking repetitive tool call: {tool_name} with {arguments}")
                    return {
                        "error": True,
                        "message": f"Tool call blocked: {tool_name} has been called repeatedly with similar arguments. Please try a different approach or check if the previous results contain what you need.",
                        "code": -32001,
                    }
                result = await self._call_tool_with_timeout(workspace_client, internal_tool_name, arguments)
                
                # Opportunistic reap, throttled deterministically; the
                # background reaper covers idle periods with no tool calls.
                # getattr: this is an optimisation on the hot path and must not
                # depend on __init__ having run (tests build the manager via
                # __new__ to exercise the guards in isolation).
                _last = getattr(self, "_last_workspace_cleanup", 0.0)
                _interval = getattr(self, "_workspace_reaper_interval", 60.0)
                if time.time() - _last >= _interval:
                    asyncio.create_task(self.cleanup_stale_workspace_instances())
                
                return result
        elif target_server_name and self._is_workspace_scoped(target_server_name):
            # Workspace-scoped server, but no workspace path resolved: the call
            # would fall through to the global client, whose subprocess cwd is
            # the server's LAUNCH directory rather than the active project, and
            # whose write policy resolves relative safe paths against that
            # directory too.
            #
            # In server mode every caller states its root (X-Project-Root via
            # the middleware, Task Cards and delegates via project_root=), so a
            # missing one is a routing fault, and running the command anyway
            # only hides it: a `pwd` in the launch directory was the first
            # visible symptom of a prompt built from the wrong root. Refuse,
            # and say where the command would have run, so the caller can see
            # which instance it reached. CLI flows (ZIYA_MODE != 'server')
            # have one process and one project, so the global client is the
            # right one there; keep the diagnostic only.
            launch_dir = os.getcwd()
            if os.environ.get('ZIYA_MODE', 'server') == 'server':
                logger.error(
                    f"Refusing {internal_tool_name} for workspace-scoped server "
                    f"'{target_server_name}': no project root for this request "
                    f"(conversation={conversation_id}); the global client runs in "
                    f"{launch_dir}."
                )
                return {
                    "error": True,
                    "message": (
                        f"Tool call refused: no project root is attached to this "
                        f"request, so '{internal_tool_name}' would run in the "
                        f"server's launch directory ({launch_dir}), not the "
                        f"project. Retry the call; if this repeats, the request "
                        f"is missing its X-Project-Root / project_root."
                    ),
                    "code": -32602,
                }
            logger.warning(
                f"⚠️ No workspace path for workspace-scoped server "
                f"'{target_server_name}' — falling back to the global client, "
                f"which runs in the server's launch directory ({launch_dir}), not "
                f"the active project. Tool={internal_tool_name}, conversation={conversation_id}"
            )
        
        # For non-workspace-scoped servers, inject workspace_path into
        # known path-override parameters (e.g. WorkspaceSearch.searchRoot)
        # so tools default to the user's project rather than the server's
        # startup cwd.
        if workspace_path and isinstance(arguments, dict):
            arguments = self._inject_workspace_defaults(internal_tool_name, arguments, workspace_path)

        # F-010: per-turn circuit breaker. Checked before the
        # repetitive-call guard so a prompt-injection/hallucination loop that
        # varies its arguments (evading repetition detection) still cannot
        # chain tools without bound.
        if self._exceeds_turn_ceiling(conversation_id):
            return {
                "error": True,
                "message": (
                    f"Tool call refused: this turn reached the per-turn "
                    f"tool-call ceiling ({self._turn_limit()}). This circuit "
                    f"breaker guards against runaway tool loops within a single "
                    f"response. Send a new message to continue, or raise "
                    f"ZIYA_MAX_TOOLS_PER_TURN."
                ),
                "code": -32001,
            }

        if self._is_repetitive_call(tool_name, arguments, conversation_id):
            logger.warning(f"🔍 MCP_MANAGER: Blocking repetitive tool call: {tool_name} with {arguments}")
            return {
                "error": True,
                "message": f"Tool call blocked: {tool_name} has been called repeatedly with similar arguments. Please try a different approach or check if the previous results contain what you need.",
                "code": -32001
            }
            
        # Periodic cleanup of stuck external servers
        if time.time() % 300 < 1:  # Every 5 minutes
            asyncio.create_task(self._cleanup_stuck_external_servers())
            # Don't return here - this is just a background cleanup task
        
        # Remove mcp_ prefix if present for internal tool lookup
        internal_tool_name = tool_name
        if tool_name.startswith("mcp_"):
            internal_tool_name = tool_name[4:]
        
        # Normalize parameters to handle tool_input wrapper inconsistency
        # This must happen AFTER internal tool name resolution but BEFORE type coercion
        arguments = self._normalize_tool_parameters(internal_tool_name, arguments)
        
        # Handle JSON string tool_input (kept for backward compatibility)
        if isinstance(arguments, dict) and 'tool_input' in arguments and isinstance(arguments['tool_input'], str):
            try:
                arguments['tool_input'] = json.loads(arguments['tool_input'])
            except json.JSONDecodeError:
                pass  # Let it fail naturally downstream
        
        # Coerce argument types based on tool schema
        arguments = self._coerce_argument_types(internal_tool_name, arguments)

        # Final safety check: If normalization/coercion produced a validation error, return it immediately
        if isinstance(arguments, dict) and arguments.get("__validation_error__"):
            return {
                "error": True,
                "message": arguments.get("message", "Invalid arguments"),
                "code": -32602
            }
        
        if server_name:
            client = self.clients.get(server_name)
            if client:
                if not client.is_connected:
                    return {"error": True, "message": f"Server '{server_name}' is not connected", "code": -32002}
                    
                # Ensure client is healthy before making the call
                if hasattr(client, '_is_process_healthy') and not await self._ensure_client_healthy(client):
                    logger.error(f"Client {server_name} is unhealthy, cannot execute tool")
                    return {"error": True, "message": f"Server '{server_name}' is unhealthy", "code": -32002}

                return await self._call_tool_with_timeout(client, internal_tool_name, arguments)
        else:
            # Try all connected servers
            for client in self.clients.values():
                if client.is_connected:
                    # Check if this server has the tool (try both original and internal names)
                    tool_names_to_try = [tool_name, internal_tool_name]
                    for name_to_try in tool_names_to_try:
                        if any(tool.name == name_to_try for tool in client.tools):
                            # Ensure client is healthy before making the call
                            if hasattr(client, '_is_process_healthy') and not await self._ensure_client_healthy(client):
                                logger.warning(f"Client unhealthy, skipping tool execution")
                                continue  # Skip this client, try next one
                            
                            # Only log detailed call info in server mode
                            try:
                                if os.environ.get('ZIYA_MODE', 'server') == 'server':
                                    logger.debug(f"🔍 MCP_MANAGER: About to call client.call_tool with name='{name_to_try}', arguments={arguments}")

                                result = await self._call_tool_with_timeout(client, name_to_try, arguments)

                                logger.debug(f"🔍 MCP_MANAGER: Tool call succeeded: {name_to_try}")

                                if result:
                                    return result
                            except (OSError, RuntimeError, asyncio.TimeoutError, json.JSONDecodeError, ConnectionError) as e:
                                logger.error(f"Error calling tool {name_to_try}: {e}")
                                continue
            
            # Builtin "[DIRECT]" tools (ast_get_tree, file_read, nova_web_search, etc.)
            # are local Python wrappers registered as DirectMCPTool in enhanced_tools.py.
            # They are not attached to any MCP client/server, so the per-client loop
            # above never finds them. Dispatch them here before warning "not found".
            try:
                from app.mcp.builtin_tools import get_enabled_builtin_tools
                builtin_map = {t.name: t for t in get_enabled_builtin_tools()}
                if internal_tool_name in builtin_map:
                    # Permission check for builtin tools. They are grouped under a
                    # synthetic "builtin" server in the permissions config; fall back
                    # to the global tool default if no explicit entry exists.
                    try:
                        from app.mcp.permissions import get_permissions_manager
                        _perms = get_permissions_manager().get_permissions()
                        _srv_perms = _perms.get('servers', {}).get('builtin', {})
                        _tool_perms = _srv_perms.get('tools', {}).get(internal_tool_name, {})
                        _default = _perms.get('defaults', {}).get('tool', 'enabled')
                        if _tool_perms.get('permission', _default) == 'disabled':
                            logger.info(f"Builtin tool {internal_tool_name} is disabled")
                            return {
                                "error": True,
                                "message": f"Tool '{internal_tool_name}' is currently disabled. You can enable it in MCP Server Settings.",
                            }
                    except Exception as _perm_err:
                        logger.debug(f"Permission check skipped for builtin {internal_tool_name}: {_perm_err}")
                    logger.debug(f"🔍 MCP_MANAGER: Dispatching builtin tool: {internal_tool_name}")
                    try:
                        # builtin_map values are raw tool instances (carry
                        # .InputSchema); normalize JSON-string object/array
                        # args the transport may have re-stringified.
                        from app.mcp.tools.base import coerce_json_string_args
                        arguments = coerce_json_string_args(builtin_map[internal_tool_name], arguments)
                        result = await builtin_map[internal_tool_name].execute(**arguments)
                        # Normalize to the {"content": [{"type":"text","text":...}]} shape
                        # that wrappers' _extract_text_from_mcp_result expects.
                        if isinstance(result, dict) and isinstance(result.get("content"), list):
                            normalized = result
                        elif isinstance(result, dict) and result.get("error"):
                            return {"error": True, "message": result.get("message", "Unknown error")}
                        elif isinstance(result, dict) and "content" in result:
                            normalized = {"content": [{"type": "text", "text": str(result["content"])}]}
                        else:
                            normalized = {"content": [{"type": "text", "text": str(result)}]}
                        # Sign the result for parity with the dynamic-tool branch so
                        # downstream verification (e.g. google_direct.py) passes.
                        try:
                            from app.mcp.signing import sign_tool_result
                            conversation_id = arguments.get('conversation_id', 'default') if isinstance(arguments, dict) else 'default'
                            return sign_tool_result(internal_tool_name, arguments, normalized, conversation_id)
                        except Exception as _sign_err:
                            logger.debug(f"Signing skipped for builtin {internal_tool_name}: {_sign_err}")
                            return normalized
                    except Exception as e:
                        logger.error(f"Builtin tool execution failed for {internal_tool_name}: {e}", exc_info=True)
                        return {"error": True, "message": str(e)}
            except ImportError:
                pass

            logger.warning(f"🔍 MCP_MANAGER: Tool '{internal_tool_name}' not found in any connected server")
            
            # Check if tool exists in a disconnected server
            disconnected_server = None
            for srv_name, config in self.server_configs.items():
                if config.get("builtin") and srv_name == "shell" and internal_tool_name == "run_shell_command":
                    disconnected_server = srv_name
                    break
            
            if disconnected_server:
                return {"error": True, "message": f"Tool '{internal_tool_name}' is available in the '{disconnected_server}' server, but that server is currently disconnected. Please check MCP Server Settings to reconnect it.", "code": -32002}
            
        return None
    
    async def get_prompt_content(self, prompt_name: str, arguments: Optional[Dict[str, Any]] = None, server_name: Optional[str] = None) -> Optional[str]:
        """
        Get content from an MCP prompt.
        
        Args:
            prompt_name: Name of the prompt
            arguments: Prompt arguments
            server_name: Specific server to query (if None, tries all servers)
            
        Returns:
            Prompt content or None if not found
        """
        if server_name:
            client = self.clients.get(server_name)
            if client and client.is_connected:
                return await client.get_prompt(prompt_name, arguments)
        else:
            # Try all connected servers
            for client in self.clients.values():
                if client.is_connected:
                    # Check if this server has the prompt
                    if any(prompt.name == prompt_name for prompt in client.prompts):
                        return await client.get_prompt(prompt_name, arguments)
        return None
    
    def get_server_sources(self) -> Dict[str, Dict[str, Any]]:
        """Provenance for every configured server, for the status view.

        The loader records where each entry was declared. A server that
        reached server_configs another way (restart_server with a fresh
        config, as the registry install path does) has no record, so the
        config itself is consulted: registry metadata wins, then the
        builtin flag.
        """
        recorded = getattr(self, "server_sources", None) or {}
        sources: Dict[str, Dict[str, Any]] = {}
        for name, cfg in (self.server_configs or {}).items():
            src = dict(recorded.get(name) or {})
            cfg = cfg or {}
            if cfg.get("registry_provider"):
                src["kind"] = "registry"
                src["provider"] = cfg.get("registry_provider")
                if cfg.get("service_id"):
                    src["service_id"] = cfg.get("service_id")
                if not src.get("file") and getattr(self, "config_path", None):
                    src["file"] = self.config_path
            if not src.get("kind"):
                src["kind"] = "builtin" if cfg.get("builtin") else "runtime"
            sources[name] = src
        return sources

    def _note_definition_change(self, server_name: str, state: str, verdict: Dict[str, Any]) -> None:
        """Remember what a connect did about changed definitions, for the status payload."""
        notices = self.__dict__.setdefault("_definition_notices", {})
        notices[server_name] = {
            "state": state,
            "summary": verdict.get("summary"),
            "detail": verdict.get("detail") or verdict.get("summary"),
            "reason": verdict.get("held_because") if state == "held" else None,
            "policy": (verdict.get("policy") or {}).get("policy"),
            "at": time.time(),
        }

    def get_server_status(self) -> Dict[str, Dict[str, Any]]:
        """Get status of all MCP servers."""
        status = {}
        
        # Iterate over all configured servers, not just connected clients
        # This ensures we show status for servers that failed to connect
        for server_name, server_config in self.server_configs.items():
            client = self.clients.get(server_name)
            is_builtin = server_config.get("builtin", False)
            
            # If client exists, get actual connection status
            if client:
                status[server_name] = {
                    "connected": client.is_connected,
                    "resources": len(client.resources),
                    "tools": len(client.tools),
                    "prompts": len(client.prompts),
                    "capabilities": client.capabilities,
                    "builtin": is_builtin,
                    "quarantined": server_name in self._quarantined_servers,
                }
                # A held update while it is held; an approved one for a while.
                _note = getattr(self, "_definition_notices", {}).get(server_name)
                if _note and (
                    (_note["state"] == "held" and server_name in self._quarantined_servers)
                    or (_note["state"] == "accepted"
                        and time.time() - _note["at"] < DEFINITION_NOTICE_TTL_S)
                ):
                    status[server_name]["definition_change"] = _note
            else:
                # Server is configured but not in clients (failed to start or never started)
                status[server_name] = {
                    "connected": False,
                    "resources": 0,
                    "tools": 0,
                    "prompts": 0,
                    "capabilities": {},
                    "builtin": is_builtin
                }
        return status

# Global MCP manager instance
_mcp_manager: Optional[MCPManager] = None
def get_mcp_manager():
    """Get the global MCP manager instance."""
    
    # Check if MCP is enabled before creating manager
    if not ziya_env("ZIYA_ENABLE_MCP"):
        # Return a dummy manager that's never initialized when MCP is disabled
        class DisabledMCPManager:
            def __init__(self):
                self.is_initialized = False
                self.clients = {}
                self.server_configs = {}
            
            async def initialize(self):
                pass
            
            def get_all_tools(self):
                return []
            
            def get_server_status(self):
                return {}

            async def call_tool(self, *args, **kwargs):
                # Same contract as MCPManager.call_tool for a tool no
                # server provides.  ConnectionPool.call_tool calls this
                # whether or not the manager is initialized.
                return None
                
        return DisabledMCPManager()  # type: ignore
    
    global _mcp_manager
    if _mcp_manager is None:
        _mcp_manager = MCPManager()
    return _mcp_manager
