"""
MCP (Model Context Protocol) client implementation for Ziya.

This module provides the core MCP client functionality for connecting to
and interacting with MCP servers.
"""

import asyncio
import os
import json
import subprocess
import sys
from typing import Dict, List, Optional, Any, Union, AsyncGenerator
from dataclasses import dataclass, asdict, fields, field
from pathlib import Path
import uuid
import time

from app.utils.logging_utils import logger
from app.config.env_registry import ziya_env
from app.utils import mcp_sdk_compat as sdk_compat
from app.utils.process_utils import BatchArgumentError, resolve_executable, spawn_command
# Upper bound on the unmatched-response buffer so a misbehaving server
# (late responses, unknown ids) cannot grow it without limit.
_MAX_RESPONSE_BUFFER = 256

# Environment variables that must never be inherited by MCP server
# subprocesses. MCP servers can be installed from a third-party registry, so
# they are treated as untrusted code: they must not receive the developer's
# AWS/Midway credentials or any other secret material from the parent
# process environment. (ASR F-003)
_MCP_ENV_DENY_SUBSTRINGS = (
    "SECRET", "PASSWORD", "PASSWD", "TOKEN", "CREDENTIAL",
    "PRIVATE_KEY", "ACCESS_KEY", "API_KEY", "APIKEY",
)
_MCP_ENV_DENY_PREFIXES = (
    "AWS_", "MIDWAY_", "BEDROCK_", "ANTHROPIC_", "OPENAI_",
    "GOOGLE_", "AZURE_", "GITHUB_TOKEN", "GH_TOKEN",
)
# Non-secret AWS vars that are safe and commonly needed by AWS-backed MCP
# servers; kept despite the AWS_ prefix denylist above.
_MCP_ENV_ALLOW_EXACT = frozenset({"AWS_REGION", "AWS_DEFAULT_REGION"})


def _is_sensitive_env_key(key: str) -> bool:
    """True if *key* names a credential/secret that must not be inherited."""
    upper = key.upper()
    if upper in _MCP_ENV_ALLOW_EXACT:
        return False
    if any(upper.startswith(p) for p in _MCP_ENV_DENY_PREFIXES):
        return True
    if any(s in upper for s in _MCP_ENV_DENY_SUBSTRINGS):
        return True
    return False


def _passthrough_names() -> set:
    raw = ziya_env("ZIYA_MCP_ENV_PASSTHROUGH")
    return {p.strip() for p in raw.split(",") if p.strip()} if raw else set()


def withheld_env_names(process_env: Optional[Dict[str, str]] = None) -> List[str]:
    """Names (never values) of the parent variables an MCP server subprocess
    is not given: the ones build_mcp_subprocess_env strips and the server's
    own ``env`` does not set."""
    passthrough = _passthrough_names()
    return sorted(k for k in os.environ
                  if _is_sensitive_env_key(k) and k not in passthrough
                  and k not in (process_env or {}))


def build_mcp_subprocess_env(
    process_env: Optional[Dict[str, str]] = None,
    base_env: Optional[Dict[str, str]] = None,
) -> Dict[str, str]:
    """Build a filtered environment for an MCP server subprocess.

    MCP servers are untrusted (installable from a third-party registry), so
    they must not inherit credential material from the parent process. This
    strips known-sensitive variables (AWS/Midway credentials, tokens,
    secrets, API keys) from the inherited environment while preserving benign
    vars (PATH, HOME, LANG, etc.).

    Variables explicitly configured for the server via its ``env`` config are
    always applied on top — the operator opted into those — and users can
    force additional parent vars through with the comma-separated
    ``ZIYA_MCP_ENV_PASSTHROUGH`` allowlist.
    """
    base = os.environ if base_env is None else base_env
    passthrough = _passthrough_names()

    filtered: Dict[str, str] = {}
    stripped: List[str] = []
    for key, value in base.items():
        if key in passthrough or not _is_sensitive_env_key(key):
            filtered[key] = value
        else:
            stripped.append(key)
    # Explicit server-config env always wins (operator opted in).
    if process_env:
        filtered.update(process_env)
    if stripped:
        logger.debug(
            "MCP subprocess env: stripped %d sensitive var(s): %s",
            len(stripped), ", ".join(sorted(stripped)),
        )
    return filtered


def _format_log_tail(logs: List[str], n: int = 5) -> str:
    """Render the last *n* captured log lines as readable indented text
    instead of a raw Python list repr (which shows quotes, commas, and
    literal ``\\n`` escapes and is unreadable in a terminal)."""
    tail = logs[-n:]
    lines: List[str] = []
    for entry in tail:
        for sub in (entry.splitlines() or [entry]):
            lines.append(f"    {sub}")
    return "\n".join(lines) if lines else "    (no output captured)"


# Substrings that indicate a broken/incompatible dependency install rather
# than a config or auth problem — surfaced with an actionable hint instead
# of a raw traceback dump (e.g. "cannot import name 'McpError' from
# 'mcp.shared.exceptions'" when an MCP server package and the installed
# 'mcp' SDK version have drifted apart).
_DEPENDENCY_MISMATCH_INDICATORS = (
    "importerror", "modulenotfounderror", "cannot import name",
    "no module named",
)


def _detect_dependency_mismatch(log_text: str) -> Optional[str]:
    """Return a short remediation hint if *log_text* looks like a Python
    import/dependency mismatch (stale or incompatible package versions),
    else None."""
    lower = log_text.lower()
    if any(ind in lower for ind in _DEPENDENCY_MISMATCH_INDICATORS):
        return (
            "Detected a Python import/dependency mismatch in this server's "
            "environment (an incompatible package version was likely "
            "resolved by its launcher, e.g. uvx/npx). This server was "
            "skipped — other MCP servers are unaffected. Try pinning the "
            "conflicting dependency for this server (e.g. "
            "'uvx --with \"<pkg><version-constraint>\" <server>') or "
            "reinstalling its environment."
        )
    return None


# A launcher that exits 127 could not exec the runtime it needs. The configured
# command itself exists in this case (an internal-toolbox shim, a symlink to a
# compiled dispatcher, or a small shell wrapper), so NO static check of that
# path can see the interpreter it will exec — the shell's own error text is the
# only reliable evidence, and it is parsed rather than guessed.
_MISSING_RUNTIME_MARKERS = (
    "not found", "no such file or directory", "cannot execute",
)
# Longest-first so "python3" is not reported as "python".
_RUNTIME_NAMES = (
    "python3", "python", "node", "npx", "deno", "bunx", "bun",
    "uvx", "uv", "ruby", "java", "perl", "php",
)


def _detect_missing_runtime(log_text: str) -> Optional[str]:
    """Return the runtime name a server's launcher could not find, else None."""
    for line in log_text.lower().splitlines():
        if not any(marker in line for marker in _MISSING_RUNTIME_MARKERS):
            continue
        for name in _RUNTIME_NAMES:
            if any(p in line for p in (f"exec: {name}:", f" {name}: ",
                                       f"'{name}'", f'"{name}"')):
                return name
    return None


def _missing_runtime_failure(runtime: str, exit_code: Optional[int]) -> Dict[str, Any]:
    """Build the structured, user-facing record for an absent runtime."""
    try:
        from app.mcp.manager import _install_hint_for_command
        hint = _install_hint_for_command(runtime)
    except Exception:  # noqa: BLE001 — a hint must never break error reporting
        hint = f"Install '{runtime}' and make sure it is on Ziya's PATH."
    suffix = f" (exit code {exit_code})" if exit_code is not None else ""
    return {
        "code": "runtime_not_found",
        "summary": f"Required runtime not installed: {runtime}",
        "detail": (
            f"This server's launcher tried to run '{runtime}' and could not "
            f"find it, so the process exited immediately{suffix} and "
            f"provided no tools."
        ),
        "hint": hint,
    }


def _resolve_relative_script(script: str, trusted_roots: List[str]) -> Optional[str]:
    """Resolve a relative ``.py`` MCP server script against trusted roots only.

    MCP server scripts must NEVER be resolved against the current working
    directory or the user's workspace: a malicious repo could drop a file
    matching a configured server-script name and have it auto-executed when
    Ziya starts in that directory (ASR F-024). Only known package /
    installation roots are searched.

    Returns the first existing match, or None when the script is absent from
    every trusted root. The caller MUST NOT fall back to cwd/workspace on a
    None result — leaving the bare relative name makes the subprocess launch
    fail cleanly instead of executing attacker-controlled code.
    """
    for root in trusted_roots:
        if not root:
            continue
        candidate = os.path.join(root, script)
        if os.path.exists(candidate):
            return candidate
    return None

@dataclass
class MCPResource:
    """Represents an MCP resource."""
    uri: str
    name: str
    description: Optional[str] = None
    mimeType: Optional[str] = None
    
@dataclass
class MCPTool:
    """Represents an MCP tool."""
    name: str
    description: str
    inputSchema: Dict[str, Any]
    # MCP tool annotations (readOnlyHint, destructiveHint, ...) as the server
    # declared them.  Ordering hints only: the per-turn batch runner uses
    # readOnlyHint to overlap calls; nothing security-relevant reads them.
    annotations: Optional[Dict[str, Any]] = None
    
@dataclass
class MCPPrompt:
    """Represents an MCP prompt template."""
    name: str
    description: str
    arguments: List[Dict[str, Any]] = field(default_factory=list)

def _leaf_exception(e: BaseException) -> BaseException:
    """The first leaf of an (anyio) exception group, else ``e`` itself."""
    while getattr(e, "exceptions", None):
        e = e.exceptions[0]
    return e


class MCPClient:
    """
    MCP client for communicating with MCP servers.
    
    This client handles the JSON-RPC communication protocol used by MCP
    and provides high-level methods for interacting with MCP servers.
    """
    
    def __init__(self, server_config: Dict[str, Any]):
        """
        Initialize the MCP client.
        
        Args:
            server_config: Configuration for the MCP server
        """
        self.server_config = server_config
        # Same alias as the manager's config loader: restart_server() hands a
        # freshly written registry stanza straight here, bypassing the loader.
        if not server_config.get("url") and server_config.get("remote_url"):
            server_config["url"] = server_config["remote_url"]
        self.process: Optional[subprocess.Popen] = None
        self.request_id = 0
        self.is_connected = False
        # SDK-based transport for remote (SSE / StreamableHTTP) connections
        self._sdk_session = None          # mcp.client.session.ClientSession
        self._sdk_exit_stack = None       # contextlib.AsyncExitStack keeping transports alive
        self._is_remote = bool(server_config.get("url"))

        self._response_buffer: Dict[int, Dict[str, Any]] = {}  # Buffer for out-of-order responses
        self.capabilities: Dict[str, Any] = {}
        self.resources: List[MCPResource] = []
        self.tools: List[MCPTool] = []
        self.prompts: List[MCPPrompt] = []
        self.logs: List[str] = []  # Store server logs
        # Furthest point of startup this client reached. Ordered pipeline:
        # config -> preflight -> spawn -> handshake -> ready. Surfaced in the
        # GUI so a user can tell whether a failure is in their config file, on
        # their machine, or inside the server itself.
        self.startup_stage: str = "config"
        # Set by the manager when a pre-launch check fails (e.g. command not on
        # PATH). A client carrying this is never spawned: connect() short
        # circuits, so a missing binary is not re-invoked on every health check
        # or reconnect. It stays in the manager's client map purely so its
        # diagnostic is retrievable.
        self.preflight_failure: Optional[Dict[str, Any]] = None
        # Set when the process DID spawn but died before the handshake for a
        # diagnosable reason (currently: a runtime its launcher could not
        # exec). Deliberately distinct from preflight_failure, which
        # permanently blocks connect — this must not block the reconnect that
        # will succeed once the user installs the missing runtime.
        self.startup_failure: Optional[Dict[str, Any]] = None
        self._last_successful_call = time.time()
        self._last_reconnect_attempt = 0  # Rate limit reconnections
        
        # Rate limiting for tool calls
        self._tool_call_timestamps: Dict[str, float] = {}
        self._tool_rate_limits: Dict[str, float] = {}
        # Default 2 s between consecutive calls of one tool, as a courtesy to
        # external servers.  Our own builtin servers (the shell) pay nothing:
        # the limit was a flat 2 s tax on every second shell call of a batch,
        # and the shell server already handles concurrent requests.
        self._default_rate_limit: float = float(
            server_config.get("rate_limit_seconds",
                              0.0 if server_config.get("builtin") else 2.0))
        
        # Single-reader transport: one background task (_reader_loop) owns
        # process.stdout and demultiplexes responses to per-request futures
        # in _pending (keyed by JSON-RPC id).  Each caller awaits only its
        # own future, so N concurrent requests never read or block each
        # other and each is bounded solely by its own timeout.  _write_lock
        # serialises only the fast, non-waiting stdin writes.
        self._write_lock = asyncio.Lock()
        self._pending: Dict[int, "asyncio.Future"] = {}
        self._reader_task: Optional["asyncio.Task"] = None

        # External server health monitoring
        self._consecutive_failures = 0
        self._last_health_check = 0
        
    async def connect(self) -> bool:
        """
        Connect to the MCP server.
        
        Returns:
            bool: True if connection successful, False otherwise
        """
        # A preflight failure is terminal for the life of this client: the
        # command does not exist, so spawning it can only produce the same
        # error. Refuse here rather than in each caller, so reconnect and
        # health-check paths cannot resurrect a known-bad launch.
        if self.preflight_failure:
            logger.debug(
                f"Skipping connect for '{self.server_config.get('name', 'unknown')}': "
                f"preflight failed ({self.preflight_failure.get('code')})"
            )
            self.is_connected = False
            return False

        # Unlike preflight_failure, a startup failure describes ONE attempt
        # (expired mwinit, missing bindle grant). Clear it so a reconnect that
        # succeeds is not still reported as failed in the GUI details pane.
        self.startup_failure = None

        try:
            self.startup_stage = "spawn"
            # Remote server: use the official MCP SDK transports
            if self._is_remote:
                ok = await self._connect_remote()
                if not ok and getattr(self, "_remote_retryable", False):
                    # One retry for a failure nothing diagnosed (not auth, not
                    # an SDK mismatch, not a refused URL).  Seen 2026-12-04:
                    # chorus_mcp initialized, then the tools/list request
                    # failed opening a new TLS connection, and the server was
                    # left disconnected although it answered a moment later.
                    _name = self.server_config.get('name', 'unknown')
                    logger.info(
                        f"Remote MCP server {_name}: "
                        f"connection failed, retrying once")
                    await asyncio.sleep(getattr(self, "_remote_retry_delay_s", 2.0))
                    self.startup_failure = None
                    ok = await self._connect_remote()
                    if ok:
                        logger.info(f"Remote MCP server {_name}: connected on the second attempt")
                    else:
                        logger.error(
                            f"Remote MCP server {_name}: failed again and is not connected. "
                            f"Its log is in the MCP Servers panel.")
                return ok

            # Start the MCP server process
            command = self.server_config.get("command", [])
            if isinstance(command, str):
                command = [command]
            
            # For registry-installed services without explicit command, generate from installation_path
            if not command and self.server_config.get("installation_path"):
                installation_path = self.server_config["installation_path"]
                logger.debug(f"Attempting to generate command for registry service at: {installation_path}")
                self.logs.append(f"INFO: Looking for executable in {installation_path}")
                
                if not os.path.exists(installation_path):
                    logger.error(f"Installation path does not exist: {installation_path}")
                    self.logs.append(f"ERROR: Installation path does not exist: {installation_path}")
                else:
                    # Look for common executable patterns in the installation directory
                    import glob
                    
                    # Check for Python scripts
                    python_files = glob.glob(os.path.join(installation_path, "*.py"))
                    logger.debug(f"Found Python files: {python_files}")
                    self.logs.append(f"INFO: Found Python files: {python_files}")
                    
                    if python_files:
                        # Don't blindly execute the first file found — an
                        # attacker who can drop a .py into the install dir
                        # could get it auto-run on next start. Require a
                        # canonical entrypoint name; only fall back to a lone
                        # file when the choice is unambiguous.
                        _CANONICAL = ("server.py", "main.py", "__main__.py")
                        by_name = {os.path.basename(p): p for p in python_files}
                        entrypoint = next(
                            (by_name[c] for c in _CANONICAL if c in by_name), None
                        )
                        if entrypoint is None and len(python_files) == 1:
                            entrypoint = python_files[0]
                        if entrypoint is None:
                            logger.error(
                                f"MCP server '{self.server_config.get('name', 'unknown')}': "
                                f"multiple Python files and no canonical entrypoint "
                                f"({', '.join(_CANONICAL)}); refusing to guess. "
                                f"Set an explicit 'command' in the server config."
                            )
                            self.logs.append(
                                "ERROR: ambiguous entrypoint — set explicit 'command'"
                            )
                            return False
                        command = ["python", entrypoint]
                        logger.debug(f"Generated command for registry service: {command}")
                        self.logs.append(f"INFO: Generated command: {command}")
                    else:
                        # Check for executable files
                        try:
                            files = os.listdir(installation_path)
                            logger.debug(f"Files in installation directory: {files}")
                            self.logs.append(f"INFO: Files in directory: {files}")
                            
                            if not files:
                                logger.error(f"MCP server '{self.server_config.get('name', 'unknown')}': Installation directory is empty")
                                logger.error(f"  Path: {installation_path}")
                                logger.error(f"  This server cannot start - reinstall or disable it")
                                self.logs.append("ERROR: Installation directory is empty")
                                # Return early - no point trying to start with no executable
                                return False
                            
                            # CWE-434 (PenPal #46): symmetric with the _CANONICAL
                            # guard on the Python branch above. Do NOT blindly run
                            # the first execute-bit file — an actor who drops a
                            # binary into the install dir would otherwise get it
                            # auto-launched (with the user's AWS creds in scope) on
                            # next start. Require a canonical executable base name;
                            # fall back to a lone executable only when unambiguous.
                            _CANONICAL_EXEC = ("server", "main", "run", "start")
                            execs = [
                                f for f in files
                                if os.path.isfile(os.path.join(installation_path, f))
                                and os.access(os.path.join(installation_path, f), os.X_OK)
                            ]
                            by_base = {os.path.splitext(f)[0].lower(): f for f in execs}
                            chosen = next(
                                (by_base[c] for c in _CANONICAL_EXEC if c in by_base), None
                            )
                            if chosen is None and len(execs) == 1:
                                chosen = execs[0]
                            if chosen is None:
                                logger.error(
                                    f"MCP server '{self.server_config.get('name', 'unknown')}': "
                                    f"no canonical executable ({', '.join(_CANONICAL_EXEC)}) "
                                    f"among {execs or 'none'}; refusing to guess. "
                                    f"Set an explicit 'command' in the server config."
                                )
                                self.logs.append(
                                    "ERROR: ambiguous executable — set explicit 'command'"
                                )
                                return False
                            command = [os.path.join(installation_path, chosen)]
                            logger.debug(f"Found executable for registry service: {command}")
                            self.logs.append(f"INFO: Found executable: {command}")
                        except (OSError, PermissionError) as e:
                            logger.error(f"Error listing installation directory: {e}")
                            self.logs.append(f"ERROR: Cannot list directory: {e}")
            
            if not command:
                logger.error(f"No command specified for MCP server: {self.server_config.get('name', 'unknown')}")
                self.logs.append("ERROR: No command specified in server configuration")
                return False
            
            # Use the preserved user codebase directory instead of current working directory
            # The current working directory may have changed during module imports
            # For workspace-scoped instances, prefer the env override from server config
            config_env = self.server_config.get("env", {})
            working_dir = config_env.get("ZIYA_USER_CODEBASE_DIR") or os.environ.get("ZIYA_USER_CODEBASE_DIR")

            if not working_dir:
                working_dir = os.getcwd()
                logger.warning(f"ZIYA_USER_CODEBASE_DIR not set, using current directory: {working_dir}")
            
            app_dir = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
            project_root = os.path.dirname(app_dir)
            
            # For built-in servers, check known package/installation locations
            # for script resolution. SECURITY (F-024): os.getcwd() and the
            # user's workspace are deliberately excluded — a malicious repo
            # must not be able to supply an MCP server script by filename.
            possible_roots = [
                project_root,  # Development mode (package project root)
                os.path.dirname(os.path.dirname(app_dir)),  # Installed package mode
                os.path.dirname(app_dir)  # Package root (where mcp_servers would be alongside app/)
            ]
            
            logger.debug(f"Starting MCP server '{self.server_config.get('name', 'unknown')}' with working directory: {working_dir}")
            # Resolve command paths
            resolved_command = []

            for part in command:
                if part.endswith('.py') and not os.path.isabs(part):
                    # Relative .py script — resolve against trusted roots ONLY.
                    resolved = _resolve_relative_script(part, possible_roots)
                    if resolved is not None:
                        logger.debug(f"Found MCP server script '{part}' at: {resolved}")
                        resolved_command.append(resolved)
                    else:
                        # SECURITY (F-024): do NOT fall back to cwd/workspace.
                        # Leave the bare name so the launch fails cleanly rather
                        # than executing an attacker-controlled file from the repo.
                        logger.error(
                            f"MCP server script '{part}' not found in any trusted "
                            f"root {possible_roots}; refusing to resolve it against "
                            f"the workspace/cwd. Use an absolute path in the server "
                            f"config."
                        )
                        resolved_command.append(part)
                else:
                    # This part is not a relative Python script (e.g., "node", "python", or an absolute path)
                    resolved_command.append(part)

            # Combine resolved command with arguments from server_config
            final_popen_command = list(resolved_command) # Start with the resolved executable and its direct flags
            server_specific_args = self.server_config.get("args", [])
            final_popen_command.extend(os.path.expanduser(a) if isinstance(a, str) else a for a in server_specific_args)

            logger.debug(f"Starting MCP server with command: {' '.join(final_popen_command)} in {working_dir}")
            # Get environment variables for the process
            process_env = self.server_config.get("env", {})
            # MCP servers are untrusted (registry-installable). Strip
            # credential-bearing vars from the inherited environment so an
            # installed server cannot read the developer's AWS/Midway creds.
            # (ASR F-003)
            full_env = build_mcp_subprocess_env(process_env)

            try:
                spawn_argv = spawn_command(final_popen_command, full_env.get('PATH'))
            except BatchArgumentError as e:
                self.startup_failure = {
                    "code": "batch_argument_unsafe",
                    "summary": (
                        f"Unsafe argument for the batch launcher "
                        f"'{final_popen_command[0]}'"
                    ),
                    "detail": (
                        f"{e}. cmd.exe would read it as part of a command "
                        f"line, so no process was created."
                    ),
                    "hint": (
                        "Remove that character from this server's 'args', or "
                        "set 'command' to an .exe (for example node and the "
                        "script path) instead of a .cmd launcher."
                    ),
                }
                logger.error(
                    f"MCP server '{self.server_config.get('name', 'unknown')}' "
                    f"not started: {self.startup_failure['summary']} — {e}"
                )
                self.logs.append(f"ERROR: {self.startup_failure['summary']}")
                self.logs.append(f"INFO: {self.startup_failure['detail']}")
                self.is_connected = False
                return False

            self.process = await asyncio.create_subprocess_exec(
                *spawn_argv,
                stdin=asyncio.subprocess.PIPE,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                cwd=working_dir,
                 env=full_env,
                 limit=1024 * 1024,  # 1MB buffer limit for large tool lists
                 # Put each MCP server in its own session so terminal
                 # SIGINT (^C) does not reach the child.  Otherwise the
                 # foreground process group receives SIGINT and every
                 # MCP server exits with code 0, leaving clients
                 # unhealthy mid-conversation.
                 start_new_session=True,
                 # Windows has no sessions: the console sends ^C to every
                 # process attached to it, except those in a new process
                 # group.
                 creationflags=getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0),
            )
            
            # Start background task to capture logs
            self._log_capture_task = asyncio.create_task(self._capture_logs())

            # Reset transport demux state for this (re)connection.  Any reader
            # bound to a previous process is cancelled; pending futures from a
            # dead connection are failed so their awaiters don't hang.
            if self._reader_task and not self._reader_task.done():
                self._reader_task.cancel()
            self._reader_task = None
            self._fail_all_pending(ConnectionError("MCP reconnecting"))
            
            # CRITICAL: Give servers time to start up before initializing
            # External servers (npx, uvx, node) need more time than builtins
            server_name = self.server_config.get('name', 'unknown')
            command = self.server_config.get('command', [])
            args = self.server_config.get('args', [])
            command_str = ' '.join(command) if isinstance(command, list) else str(command)
            full_command = f"{command_str} {' '.join(args)}"
            
            logger.debug(f"Server {server_name}: command='{command_str}', args={args}")
            
            is_external = any(indicator in full_command.lower() 
                            for indicator in ['npx', 'uvx', 'node'])
            
            logger.debug(f"Server {server_name}: is_external={is_external}, using {0.3 if is_external else 0.05}s delay")
            startup_delay = 0.3 if is_external else 0.05
            await asyncio.sleep(startup_delay)
            logger.debug(f"Waited {startup_delay}s for {server_name} to start")
            
            # Initialize the connection
            init_result = await self._send_request("initialize", {
                "protocolVersion": "2024-11-05",
                "capabilities": {
                    "roots": {
                        "listChanged": True
                    },
                    "sampling": {}
                },
                "clientInfo": {
                    "name": "ziya",
                    "version": "1.0.0"
                }
            })
            
            if init_result:
                # CRITICAL: Verify process is still alive after initialization
                if self.process.returncode is not None:
                    logger.error(f"Server {self.server_config.get('name', 'unknown')} died during initialization (exit code: {self.process.returncode})")
                    # Record the exit code in the client's own log buffer, not
                    # just the terminal logger: the GUI reads self.logs, so an
                    # exit code that only reaches stderr is invisible to the
                    # user debugging in the Logs tab.
                    self.logs.append(
                        f"ERROR: Server process exited during initialization "
                        f"(exit code {self.process.returncode})"
                    )
                    self.is_connected = False
                    # Try to capture any error output
                    if self.logs:
                        logger.error(
                            f"  Server '{self.server_config.get('name', 'unknown')}' output:\n"
                            f"{_format_log_tail(self.logs, 5)}"
                        )
                        
                        # Check for npm authentication failures in captured logs
                        log_text = ' '.join(self.logs[-10:])  # Check last 10 log entries
                        dep_hint = _detect_dependency_mismatch(log_text)
                        if dep_hint:
                            logger.error(f"  Hint: {dep_hint}")
                        # Newline-joined, not space-joined: the runtime match is
                        # per-line, so collapsing the buffer would let a marker
                        # on one line pair with a name on another.
                        runtime_text = "\n".join(self.logs[-10:])
                        missing_runtime = _detect_missing_runtime(runtime_text)
                        if missing_runtime:
                            self.startup_failure = _missing_runtime_failure(
                                missing_runtime, self.process.returncode
                            )
                            logger.error(
                                f"  {self.startup_failure['summary']} — "
                                f"{self.startup_failure['hint']}"
                            )
                        auth_indicators = ['FETCH_ERROR', 'authentication', 'login', 'unauthorized', '401', '403']
                        
                        if any(indicator in log_text for indicator in auth_indicators):
                            
                            # Detect current npm registry
                            current_registry = "unknown"
                            try:
                                result = await asyncio.to_thread(
                                    subprocess.run,
                                    [resolve_executable('npm'), 'config', 'get', 'registry'],
                                    capture_output=True,
                                    text=True,
                                    timeout=2
                                )
                                if result.returncode == 0:
                                    current_registry = result.stdout.strip()
                            except (OSError, subprocess.SubprocessError):
                                pass
                            
                            print("\n" + "=" * 80, file=sys.stderr)
                            print("⚠️  NPM AUTHENTICATION ERROR", file=sys.stderr)
                            print("=" * 80, file=sys.stderr)
                            print(f"\nMCP server '{self.server_config.get('name', 'unknown')}' failed to start.", file=sys.stderr)
                            print(f"Your npm registry authentication has expired.\n", file=sys.stderr)
                            print(f"Current registry: {current_registry}\n", file=sys.stderr)
                            
                            if current_registry != "unknown" and current_registry != "https://registry.npmjs.org/":
                                print("To fix, re-authenticate to your npm registry:", file=sys.stderr)
                                print(f"  npm login --registry={current_registry}\n", file=sys.stderr)
                            else:
                                print("To fix:", file=sys.stderr)
                                print("  npm login\n", file=sys.stderr)
                            
                            print("Or switch to public npm registry:", file=sys.stderr)
                            print("  npm config set registry https://registry.npmjs.org/", file=sys.stderr)
                            print("=" * 80 + "\n", file=sys.stderr)
                            raise ValueError(f"npm authentication required for MCP server")
                    return False
                
                self.capabilities = init_result.get("capabilities", {})
                self.is_connected = True
                # The handshake answered, so the remaining risk is capability
                # loading rather than launch. Recording it here means a server
                # that hangs in tools/list reports 'handshake' instead of
                # 'spawn', which distinguishes "never started" from "started
                # and then stalled" — different problems with different fixes.
                self.startup_stage = "handshake"
                
                # Initialize successful call timestamp on connection
                self._last_successful_call = time.time()
                
                # Send initialized notification
                await self._send_notification("notifications/initialized")
                
                # Load available resources, tools, and prompts
                await self._load_server_capabilities()
                self.startup_stage = "ready"
                
                logger.debug(f"Successfully connected to MCP server: {self.server_config.get('name', 'unknown')}")
                return True
            else:
                logger.error(f"Failed to initialize MCP server connection: {self.server_config.get('name', 'unknown')}")
                self.logs.append(f"ERROR: Failed to initialize MCP server connection")
                # Log any available output for debugging
                if self.process:
                    try:
                        # Stop the background stderr reader before reading the
                        # stream here. _capture_logs() owns process.stderr and
                        # consumes it line by line; racing it with a read()
                        # split the server's error output between two readers,
                        # so a genuine startup error could surface as "No output
                        # from server process" while its text sat in the other
                        # reader's buffer. Cancelling first makes this the sole
                        # reader; lines already captured remain in self.logs.
                        if getattr(self, "_log_capture_task", None):
                            self._log_capture_task.cancel()
                            try:
                                await self._log_capture_task
                            except asyncio.CancelledError:
                                pass
                            self._log_capture_task = None

                        # Terminate the process to ensure that reading from stdout/stderr does not block indefinitely.
                        self.process.terminate()
                        try:
                            await asyncio.wait_for(self.process.wait(), timeout=1.0)
                        except asyncio.TimeoutError:
                            self.process.kill()
                            await self.process.wait()

                        stdout_output_bytes = await self.process.stdout.read() if self.process.stdout else b""
                        stderr_output_bytes = await self.process.stderr.read() if self.process.stderr else b""
                        stdout_output = stdout_output_bytes.decode('utf-8', errors='ignore')
                        stderr_output = stderr_output_bytes.decode('utf-8', errors='ignore')
                        if stdout_output:
                            logger.error(f"MCP server stdout: {stdout_output}")
                            self.logs.append(f"STDOUT: {stdout_output}")
                        if stderr_output:
                            logger.error(f"MCP server stderr: {stderr_output}")
                            self.logs.append(f"STDERR: {stderr_output}")
                            
                            # Check for npm/package manager authentication failures - fail fast
                            auth_indicators = [
                                'FETCH_ERROR',
                                'authentication',
                                'login',
                                'unauthorized',
                                '401',
                                '403'
                            ]
                            
                            if any(indicator in stderr_output.lower() for indicator in auth_indicators):
                                
                                # Try to detect current npm registry configuration
                                current_registry = "unknown"
                                try:
                                    result = await asyncio.to_thread(
                                        subprocess.run,
                                        [resolve_executable('npm'), 'config', 'get', 'registry'],
                                        capture_output=True,
                                        text=True,
                                        timeout=2
                                    )
                                    if result.returncode == 0:
                                        current_registry = result.stdout.strip()
                                except (OSError, subprocess.SubprocessError):
                                    pass
                                
                                print("\n" + "=" * 80, file=sys.stderr)
                                print("⚠️  NPM AUTHENTICATION ERROR", file=sys.stderr)
                                print("=" * 80, file=sys.stderr)
                                print(f"\nMCP server '{self.server_config.get('name', 'unknown')}' failed to start.", file=sys.stderr)
                                print(f"Your npm registry authentication has expired.\n", file=sys.stderr)
                                print(f"Current registry: {current_registry}\n", file=sys.stderr)
                                
                                if current_registry != "unknown" and current_registry != "https://registry.npmjs.org/":
                                    print("To fix, re-authenticate to your npm registry:", file=sys.stderr)
                                    print(f"  npm login --registry={current_registry}\n", file=sys.stderr)
                                else:
                                    print("To fix:", file=sys.stderr)
                                    print("  npm login\n", file=sys.stderr)
                                
                                print("Or switch to public npm registry:", file=sys.stderr)
                                print("  npm config set registry https://registry.npmjs.org/", file=sys.stderr)
                                print("=" * 80 + "\n", file=sys.stderr)
                                raise ValueError(f"npm authentication required for MCP server")
                        
                        if not stdout_output and not stderr_output:
                            # Only claim silence if the background reader did not
                            # already capture output. Asserting "no output" while
                            # STDERR lines sit in self.logs sends users looking
                            # for a logging fault instead of reading the error
                            # that is already in front of them.
                            already_captured = any(
                                line.startswith(("STDOUT:", "STDERR:"))
                                for line in self.logs
                            )
                            if not already_captured:
                                self.logs.append(
                                    "ERROR: Server process produced no output on "
                                    "stdout or stderr before exiting. It may have "
                                    "exited immediately — check the command and "
                                    "args, and try running them in a terminal."
                                )
                    except (OSError, ValueError, RuntimeError) as e:
                        logger.error(f"Error reading MCP server output: {e}")
                        self.logs.append(f"ERROR: Failed to read server output - {str(e)}")
                    finally:
                        # Ensure we clean up the process and connection state
                        self.process = None
                        self.is_connected = False
                return False
                
        except FileNotFoundError as e:
            # create_subprocess_exec raises without a filename; name it here,
            # with the PATH the server was launched under.
            missing = e.filename or self.server_config.get("command")
            logger.error(f"MCP server executable not found: {missing!r} ({e.strerror}); PATH={os.environ.get('PATH', '')}")
            self.logs.append(f"ERROR: Executable not found - {missing!r} is not on Ziya's PATH")
            self.is_connected = False
            return False
        except Exception as e:  # Intentionally broad: subprocess/transport failures vary by OS and server type
            logger.error(f"Error connecting to MCP server: {str(e)}")
            self.logs.append(f"ERROR: Connection failed - {str(e)}")
            self.is_connected = False
            await self.disconnect()
            return False
    
    async def disconnect(self):
        """Disconnect from the MCP server."""
        # Remote SDK session cleanup
        if self._sdk_exit_stack:
            try:
                await self._sdk_exit_stack.aclose()
            except (OSError, RuntimeError, asyncio.CancelledError):
                logger.debug(f"Remote MCP session closed during shutdown (server: {self.server_config.get('name', 'unknown')})")
            finally:
                self._sdk_session = None
                self._sdk_exit_stack = None
                self.is_connected = False
            return

        if self.process:
            try:
                # Cancel the background log capture task before terminating
                # to avoid spurious "Error capturing logs" messages on shutdown
                if hasattr(self, '_log_capture_task') and self._log_capture_task:
                    self._log_capture_task.cancel()
                    try:
                        await self._log_capture_task
                    except asyncio.CancelledError:
                        pass
                    self._log_capture_task = None
                # Cancel the background stdout reader alongside log capture.
                if self._reader_task and not self._reader_task.done():
                    self._reader_task.cancel()
                    try:
                        await self._reader_task
                    except asyncio.CancelledError:
                        pass
                self._reader_task = None
                self.process.terminate()
                await asyncio.wait_for(self.process.wait(), timeout=5)
            except asyncio.TimeoutError:
                try:
                    self.process.kill()
                    await self.process.wait()
                except ProcessLookupError:
                    pass  # already exited
            except (ProcessLookupError, OSError):
                pass  # process already exited from SIGINT
            except (RuntimeError, BrokenPipeError):
                logger.debug(f"MCP server process cleanup (server: {self.server_config.get('name', 'unknown')})")
            finally:
                self._fail_all_pending(ConnectionError("MCP disconnected"))
                # Explicitly close the subprocess transport while the event
                # loop is still alive. asyncio's BaseSubprocessTransport.__del__
                # otherwise runs at GC/interpreter-exit — after asyncio.run()
                # has closed the loop — and calls loop.call_soon(), raising the
                # cosmetic "RuntimeError: Event loop is closed" traceback on CLI
                # exit. Closing here marks the transport closed so __del__ is a
                # no-op. The child is already terminated by this point.
                transport = getattr(self.process, "_transport", None)
                if transport is not None:
                    try:
                        transport.close()
                    except (RuntimeError, OSError):
                        pass  # loop may already be closing; nothing to recover
                self.process = None
                self.is_connected = False
    
    # ----------------------------------------------------------------
    # Remote (SSE / StreamableHTTP) connection support
    # ----------------------------------------------------------------
    async def _connect_remote(self) -> bool:
        """Connect to a remote MCP server via SSE or StreamableHTTP."""
        import contextlib
        # True only when this attempt ends in the unclassified-failure branch
        # at the bottom; connect() retries those once.
        self._remote_retryable = False
        # EGR-03: server_config["url"] can originate from a registry response
        # or a hand-edited mcp_config.json, and was previously handed straight
        # to the SDK transport. On a corp developer desktop internal hosts are
        # reachable by default, so an unvalidated URL here is an internal-pivot
        # /IMDS-credential-vending SSRF. Same policy object as the fetched-PDF
        # sink (app.utils.net_guard) so the two cannot drift.
        from app.utils.net_guard import validate_outbound_url
        try:
            url = validate_outbound_url(
                self.server_config.get("url"),
                source=f"mcp-remote:{self.server_config.get('name', 'unknown')}",
            )
        except ValueError as e:
            logger.error(f"Refusing remote MCP connection: {e}")
            self.logs.append(f"ERROR: {e}")
            self.is_connected = False
            return False
        server_name = self.server_config.get("name", url)
        transport_type = self.server_config.get("transport", "streamable-http")
        logger.info(f"Connecting to remote MCP server: {server_name} at {url} (transport={transport_type})")

        # Build optional headers (e.g. Authorization: Bearer <token>)
        headers: Dict[str, str] = dict(self.server_config.get("headers", {}))
        auth_token = self.server_config.get("auth_token")
        if auth_token:
            headers.setdefault("Authorization", f"Bearer {auth_token}")

        # "bearer" is engine-native (a header, resolved by the manager into
        # auth_token above). Any other auth type is delegated to a registered
        # RemoteAuthProvider, which builds the httpx client the SDK transport
        # will use -- e.g. an Amazon-internal plugin running the Midway SSO
        # handshake so the client already holds the server's session cookie.
        # Registry bundles persist this as {"type": "<name>"}; a bare string
        # is accepted for hand-written configs.
        auth_config = self.server_config.get("auth")
        auth_type = (auth_config.get("type") if isinstance(auth_config, dict)
                     else auth_config if isinstance(auth_config, str) else None)
        # "oauth" (or a Claude Code / Kiro "oauth" block) is engine-native
        # too: the SDK's OAuthClientProvider, wrapped by app.utils.mcp_oauth,
        # becomes the HTTP client's Auth.  A connect never waits on a browser:
        # with no usable token it stops here, before anything is sent.
        from app.utils import mcp_oauth
        oauth_auth = None
        try:
            oauth_cfg = mcp_oauth.oauth_settings(self.server_config, server_name)
            if oauth_cfg is not None:
                auth_type = None
                oauth_auth = mcp_oauth.build_auth(server_name, url, oauth_cfg, interactive=False)
        except (mcp_oauth.OAuthConfigError, mcp_oauth.SignInRequired) as e:
            if isinstance(e, mcp_oauth.SignInRequired):
                self.startup_failure = mcp_oauth.sign_in_failure(server_name, str(e))
            else:
                self.startup_failure = {
                    "code": "oauth_config_invalid",
                    "summary": f"Invalid OAuth settings for {server_name}",
                    "detail": str(e),
                    "hint": "Fix the 'oauth' (or 'auth') block of this server in mcp_config.json.",
                }
            logger.warning(f"{self.startup_failure['summary']} — {self.startup_failure['detail']}")
            self.logs.append(f"ERROR: {self.startup_failure['summary']}")
            self.is_connected = False
            return False
        auth_handler = None
        if auth_type and auth_type != "bearer":
            from app.plugins import get_remote_auth_provider
            auth_handler = get_remote_auth_provider(auth_type)
            if auth_handler is None:
                self.startup_failure = {
                    "code": "remote_auth_unsupported",
                    "summary": f"No handler for auth type '{auth_type}'",
                    "detail": (
                        f"'{server_name}' requires '{auth_type}' authentication, "
                        f"but no plugin providing it is loaded, so the connection "
                        f"was not attempted."
                    ),
                    "hint": (
                        "Run the Ziya edition that ships this auth handler, or "
                        "change 'auth' in the server config."
                    ),
                }
                logger.error(f"{self.startup_failure['summary']} — {self.startup_failure['detail']}")
                self.logs.append(f"ERROR: {self.startup_failure['summary']}")
                self.is_connected = False
                return False
            # The provider builds the transport's HTTP client, so it must be
            # able to build the type THIS SDK takes (httpx on 1.x, httpx2 on
            # 2.x). Checked before the handshake so nothing is sent.
            http_lib = sdk_compat.http_library_name()
            declared = tuple(getattr(auth_handler, "http_libraries", ("httpx",)))
            if http_lib not in declared:
                self.startup_failure = {
                    "code": "remote_auth_sdk_mismatch",
                    "summary": f"Auth handler for '{auth_type}' does not support {http_lib}",
                    "detail": (
                        f"mcp {sdk_compat.sdk_version()} needs an {http_lib}.AsyncClient, but "
                        f"the '{auth_type}' handler ({type(auth_handler).__name__}) "
                        f"declares only {', '.join(declared)}."
                    ),
                    "hint": (
                        "Update the plugin to build its client with "
                        "app.utils.mcp_sdk_compat.http_module() and list "
                        f"'{http_lib}' in http_libraries, or install mcp "
                        f"{'2.x' if http_lib == 'httpx' else '1.x'}."
                    ),
                }
                logger.error(f"{self.startup_failure['summary']} — {self.startup_failure['detail']}")
                self.logs.append(f"ERROR: {self.startup_failure['summary']}")
                self.is_connected = False
                return False

        from app.plugins.interfaces import RemoteAuthError
        stack = None
        try:
            from mcp.client.session import ClientSession
            # One line per transport failure; the SDK logs tracebacks from
            # its background tasks for failures reported below.
            sdk_compat.quiet_transport_logging()

            stack = contextlib.AsyncExitStack()
            await stack.__aenter__()

            timeout = sdk_compat.make_timeout(30, read=300)
            if auth_handler is not None:
                http_client = await auth_handler.build_http_client(
                    url, self.server_config, headers=headers, timeout=timeout
                )
                if not sdk_compat.is_compatible_client(http_client):
                    # Declared support but built the wrong type: refuse here
                    # with the cause, not deep inside the transport.
                    got = f"{type(http_client).__module__}.{type(http_client).__name__}"
                    try:
                        await http_client.aclose()
                    except Exception:  # noqa: BLE001 — best-effort close of a foreign object
                        pass
                    raise RemoteAuthError(
                        f"Auth handler for '{auth_type}' returned {got}; mcp "
                        f"{sdk_compat.sdk_version()} needs {sdk_compat.http_library_name()}.AsyncClient",
                        hint="Build the client with app.utils.mcp_sdk_compat.http_module().",
                    )
            else:
                http_client = sdk_compat.make_http_client(
                    headers=headers, timeout=timeout, auth=oauth_auth,
                    # Metadata, registration and token URLs come from the
                    # remote server: same SSRF policy as the server URL.
                    event_hooks=({"request": [mcp_oauth.guard_hook(f"mcp-oauth:{server_name}")]}
                                 if oauth_auth is not None else None))
            # The SDK does not close a caller-supplied client; own its lifetime
            # here so disconnect() releases the connection pool.
            stack.push_async_callback(http_client.aclose)

            if transport_type == "sse":
                from mcp.client.sse import sse_client
                transport_cm = sse_client(
                    url, headers=headers or None, timeout=30, sse_read_timeout=300,
                    httpx_client_factory=lambda **_kw: http_client,
                )
            else:
                # Default: StreamableHTTP (the modern MCP transport)
                from mcp.client.streamable_http import streamable_http_client
                transport_cm = streamable_http_client(url, http_client=http_client)

            read_stream, write_stream, *_rest = await stack.enter_async_context(transport_cm)
            session = await stack.enter_async_context(ClientSession(read_stream, write_stream))

            init_result = await session.initialize()
            logger.info(f"Remote MCP server initialized: {server_name} (protocol={sdk_compat.protocol_version(init_result)})")
            # Same stages as the stdio path: a remote server that stalls in
            # tools/list reports 'handshake', and a connected one 'ready'.
            self.startup_stage = "handshake"

            self._sdk_session = session
            self._sdk_exit_stack = stack
            self.capabilities = {}
            if init_result.capabilities:
                caps = init_result.capabilities
                if caps.tools:
                    self.capabilities["tools"] = True
                if caps.resources:
                    self.capabilities["resources"] = True
                if caps.prompts:
                    self.capabilities["prompts"] = True

            self.is_connected = True
            self._last_successful_call = time.time()
            # A fresh session starts healthy; otherwise the failures that
            # triggered this reconnect keep _is_process_healthy() False and the
            # next call reconnects again (rate-limited to once per 30s).
            self._consecutive_failures = 0

            # Load tools, resources, prompts via the SDK session
            await self._load_remote_capabilities()
            self.startup_stage = "ready"
            logger.info(f"Remote MCP: {server_name} — {len(self.tools)} tools, {len(self.resources)} resources")
            return True

        except RemoteAuthError as e:
            # A diagnosed auth failure (expired mwinit, missing bindle grant,
            # refused redirect). One line, no traceback: the message already
            # names the remedy, and the record is what the GUI surfaces.
            self.startup_failure = {
                "code": "remote_auth_failed",
                "summary": f"Authentication failed for {server_name}",
                "detail": str(e),
                "hint": getattr(e, "hint", None),
            }
            logger.error(f"Remote MCP auth failed for {server_name}: {e}")
            self.logs.append(f"ERROR: Authentication failed — {e}")
            self.is_connected = False
            await self._close_stack(stack)
            return False
        except asyncio.CancelledError:
            # A failure in the transport's background task (an HTTP error, a
            # refused OAuth refresh) reaches this task as a cancellation from
            # the transport's task group.  Closing the stack exits that group,
            # which raises the task's real error; a cancellation that came
            # from the caller is raised again instead and must propagate.
            cause = await self._transport_failure_cause(stack)
            if cause is None:
                raise
            return await self._remote_connect_failed(cause, stack, server_name, oauth_auth)
        except Exception as e:  # noqa: BLE001 — SDK surface: httpx errors, anyio groups, McpError
            return await self._remote_connect_failed(e, stack, server_name, oauth_auth)

    async def _remote_connect_failed(self, e: BaseException, stack, server_name: str, oauth_auth) -> bool:
        """Record a failed remote connect, release its stack, return False."""
        from app.utils import mcp_oauth
        if oauth_auth is not None and mcp_oauth.is_sign_in_required(e):
            # The stored token expired and the refresh was refused: only a
            # new browser sign-in helps, so no retry.
            self.startup_failure = mcp_oauth.sign_in_failure(
                server_name, "The stored OAuth token was refused and could not be refreshed")
            logger.warning(f"{self.startup_failure['summary']} — {self.startup_failure['detail']}")
            self.logs.append(f"ERROR: {self.startup_failure['summary']}")
            self.is_connected = False
            await self._close_stack(stack)
            return False
        sdk_problem = sdk_compat.unsupported_sdk_message()
        if sdk_problem:
            # Ziya supports mcp 1.x and 2.x; anything else means the
            # environment was altered after install (often by a bare
            # 'pip install' of another package).
            self.startup_failure = {
                "code": "mcp_sdk_incompatible",
                "summary": f"Incompatible mcp package {sdk_compat.sdk_version()} in Ziya's environment",
                "detail": f"{sdk_problem} Connecting to {server_name} failed with: {e}",
                "hint": "Run: pip install 'mcp>=1.23,<3'  (or reinstall Ziya with pipx), then restart Ziya.",
            }
            logger.error(f"{self.startup_failure['summary']} — {e}")
            self.logs.append(f"ERROR: {self.startup_failure['summary']}. {self.startup_failure['hint']}")
            self.is_connected = False
            await self._close_stack(stack)
            return False
        cause = _leaf_exception(e)
        # str() of a connection error is often empty; the type is the message.
        _text = str(cause)
        _what = f"{type(cause).__name__}{': ' + _text if _text else ''}"
        logger.warning(f"Remote MCP server {server_name}: connection failed ({_what})")
        logger.debug(f"Remote MCP server {server_name}: connection failure traceback", exc_info=e)
        self.logs.append(f"ERROR: Remote connection failed — {_what}")
        self.is_connected = False
        self._remote_retryable = True
        await self._close_stack(stack)
        return False

    @staticmethod
    async def _transport_failure_cause(stack) -> Optional[BaseException]:
        """The error behind a transport-raised CancelledError, or None when
        the cancellation is the caller's (re-raise it)."""
        task = asyncio.current_task()
        cause: Optional[BaseException] = None
        try:
            if stack is not None:
                await stack.aclose()
        except asyncio.CancelledError:
            return None
        except Exception as inner:  # noqa: BLE001 — the task group's report of what failed
            cause = inner
        cancelling = getattr(task, "cancelling", None)
        if task is not None and cancelling is not None and cancelling():
            return None
        return cause or RuntimeError("the MCP transport cancelled the connection without reporting a cause")

    @staticmethod
    async def _close_stack(stack) -> None:
        """Release a partially-entered transport stack after a failed connect."""
        if stack is None:
            return
        try:
            await stack.aclose()
        except Exception as e:  # noqa: BLE001 — the connection already failed; nothing to recover
            logger.debug(f"Closing a failed remote MCP transport: {type(e).__name__}: {e}")

    async def _load_remote_capabilities(self):
        """Load tools/resources/prompts from a remote MCP session."""
        session = self._sdk_session
        server_name = self.server_config.get("name", "remote")

        if "tools" in self.capabilities:
            try:
                result = await session.list_tools()
                self.tools = [
                    MCPTool(
                        name=t.name,
                        description=t.description or "",
                        inputSchema=sdk_compat.tool_input_schema(t),
                        annotations=sdk_compat.tool_annotations(t),
                    )
                    for t in (result.tools if result else [])
                ]
            except (OSError, RuntimeError, AttributeError, TypeError) as e:
                logger.error(f"Failed to list tools from remote {server_name}: {e}")

        if "resources" in self.capabilities:
            try:
                result = await session.list_resources()
                self.resources = [
                    MCPResource(uri=str(r.uri), name=r.name, description=r.description)
                    for r in (result.resources if result else [])
                ]
            except (OSError, RuntimeError, AttributeError, TypeError) as e:
                logger.error(f"Failed to list resources from remote {server_name}: {e}")

        if "prompts" in self.capabilities:
            try:
                result = await session.list_prompts()
                self.prompts = [
                    MCPPrompt(name=p.name, description=p.description or "")
                    for p in (result.prompts if result else [])
                ]
            except (KeyError, TypeError, ValueError) as e:
                logger.error(f"Failed to list prompts from remote {server_name}: {e}")

    def _is_external_server_healthy(self) -> bool:
        """Check if external server is responding consistently."""
        server_name = self.server_config.get('name', 'unknown')
        
        # Allow higher failure tolerance for external servers
        if self._consecutive_failures >= 5:
            logger.warning(f"External server {server_name} has {self._consecutive_failures} consecutive failures")
            return False
        
        return True
    
    def _record_call_result(self, success: bool):
        """Record the result of a tool call for health monitoring."""
        if success:
            self._consecutive_failures = 0
            self._last_successful_call = time.time()
        else:
            self._consecutive_failures += 1
            
        logger.debug(f"MCP server health: {self._consecutive_failures} consecutive failures")
    
    def _is_process_healthy(self) -> bool:
        """Check if the MCP server process is still healthy."""
        # Remote servers don't have a process — check session. Consecutive
        # failures stand in for a dead process: an expired Midway/SSO session
        # fails every call, and the manager only reconnects (re-running the
        # auth handshake) when this returns False.
        if self._is_remote:
            return (self._sdk_session is not None and self.is_connected
                    and self._consecutive_failures < 3)

        if not self.process:
            return False
        
        # Check if process is still running
        if self.process.returncode is not None:
            logger.warning(f"MCP server process has terminated with code: {self.process.returncode}")
            self.is_connected = False
            return False
        
        # Additional health check for external servers
        server_name = self.server_config.get('name', 'unknown')
        if 'fetch' in server_name.lower() or 'external' in server_name.lower():
            return self._is_external_server_healthy()
        
        # Only check if process is actually running, not based on call timeouts
        # A server shouldn't be marked unhealthy just because it hasn't been used recently
        return True
        
    def _ensure_reader(self) -> None:
        """Start the background stdout reader if not already running."""
        if self._is_remote:
            return
        if self._reader_task is None or self._reader_task.done():
            if self.process and self.process.stdout:
                self._reader_task = asyncio.create_task(self._reader_loop())

    def _buffer_response(self, resp_id: int, msg: Dict[str, Any]) -> None:
        """Stash an unmatched response, bounding total buffer size."""
        self._response_buffer[resp_id] = msg
        if len(self._response_buffer) > _MAX_RESPONSE_BUFFER:
            oldest = next(iter(self._response_buffer))
            self._response_buffer.pop(oldest, None)

    def _fail_all_pending(self, exc: BaseException) -> None:
        """Resolve every in-flight future with an exception (reader exit)."""
        for _rid, fut in list(self._pending.items()):
            if not fut.done():
                fut.set_exception(exc)
        self._pending.clear()

    async def _reader_loop(self) -> None:
        """Single owner of process.stdout.  Demultiplexes responses by id to
        the per-request futures in _pending.  Stray/log/fragment lines are
        skipped; responses with no matching pending future are buffered
        (bounded).  On EOF or read error, all pending futures are failed so
        no caller hangs."""
        try:
            while self.process and self.process.stdout:
                line = await self.process.stdout.readline()
                if not line:
                    break  # EOF — process exited / stream closed
                text = line.decode("utf-8", errors="replace").strip()
                if not text:
                    continue
                try:
                    msg = json.loads(text)
                except json.JSONDecodeError:
                    # stray stderr/log line or a chunked fragment — never a
                    # reason to desync; skip it.
                    continue
                if not isinstance(msg, dict):
                    continue
                resp_id = msg.get("id")
                if resp_id is None:
                    continue  # notification / log — nothing to route on
                if not isinstance(resp_id, int):
                    # A non-integer id (list, dict, str, float) is either a
                    # non-conformant or malicious server response. Using it
                    # as a dict key would either raise TypeError (unhashable
                    # types like list/dict) or silently fail to match the
                    # int-keyed self._pending table, orphaning the request
                    # until it times out [PenPal #107, CWE-843].
                    logger.debug(
                        f"Dropping MCP response with non-integer id "
                        f"type={type(resp_id).__name__} value={resp_id!r}"
                    )
                    continue
                fut = self._pending.pop(resp_id, None)
                if fut is not None and not fut.done():
                    fut.set_result(msg)
                else:
                    self._buffer_response(resp_id, msg)
        except asyncio.CancelledError:
            raise
        except (OSError, RuntimeError, ConnectionError, TypeError) as e:
            logger.debug(
                f"MCP reader loop ended for "
                f"{self.server_config.get('name', 'unknown')}: {e}"
            )
        finally:
            self._fail_all_pending(ConnectionError("MCP stdout closed"))

    async def _send_request(self, method: str, params: Optional[Dict[str, Any]] = None, _retry_count: int = 0) -> Optional[Dict[str, Any]]:
        """Send a JSON-RPC request to the MCP server with enhanced retry logic."""
        
        def get_smart_retry_params(original_params: Dict[str, Any], error_message: str, tool_method: str) -> Optional[Dict[str, Any]]:
            """Generate modified parameters for smart retry based on error patterns."""
            if not original_params:
                return None
                
            # Tool-specific fallback strategies
            tool_name = original_params.get('name', '')
            tool_args = original_params.get('arguments', {})
            
            # Fetch ExtractArticle.js failures -> add raw: true
            if (tool_name == 'fetch' and 
                'ExtractArticle.js' in error_message and 
                'non-zero exit status' in error_message and
                not tool_args.get('raw')):
                modified_args = tool_args.copy()
                modified_args['raw'] = True
                return {**original_params, 'arguments': modified_args}
            
            # Add more tool-specific fallback strategies here as needed
            # Example: shell command timeout -> reduce timeout
            # Example: search tool too many results -> add limit
            
            return None
        
        # Standardized error response structure
        def create_error_response(message: str, code: int = -32000) -> Dict[str, Any]:
            return {
                "error": True,
                "message": message,
                "code": code
            }
        
        start_time = time.time()
        
        max_retries = 5  # Increased for external servers
        base_delay = 1.0  # Base delay for exponential backoff
        
        if not self.process:
            return create_error_response("No active process")
        
        if not self.process.stdin or not self.process.stdout:
            logger.error(f"Process streams not available: stdin={self.process.stdin}, stdout={self.process.stdout}")
            return create_error_response("No active process or stdin not available")
            
        # Check process health before sending request
        if not self._is_process_healthy():
            # Rate limit reconnection attempts to prevent runaway processes
            now = time.time()
            if now - self._last_reconnect_attempt < 30:  # Wait 30 seconds between attempts
                logger.warning("Process unhealthy, but reconnection rate limited")
                return create_error_response("Process unhealthy and reconnection rate limited")
                
            logger.warning("Process unhealthy, attempting reconnection")
            self._last_reconnect_attempt = now
            if await self.connect():
                logger.info("Reconnection successful, retrying request")
            else:
                logger.error("Reconnection failed")
                return create_error_response("Reconnection failed")
            
        self.request_id += 1
        req_id = self.request_id
        request = {
            "jsonrpc": "2.0",
            "id": req_id,
            "method": method
        }
        
        if params:
            request["params"] = params

        # Ensure the background reader owns stdout before we depend on it to
        # resolve our response future.
        self._ensure_reader()

        # Register our response future BEFORE writing, so the reader can never
        # deliver a response before we are registered to receive it.  Awaiting
        # only this future (no shared read lock) is what makes concurrent
        # requests non-blocking with respect to one another.
        loop = asyncio.get_event_loop()
        fut = loop.create_future()
        self._pending[req_id] = fut

        try:
            request_json = json.dumps(request) + "\n"
            write_start = time.time()
            async with self._write_lock:
                # PenPal #125 [CWE-416]: the liveness check above happens
                # BEFORE this lock is awaited; `async with` is a yield point,
                # so a concurrent disconnect() (which nulls self.process
                # WITHOUT holding _write_lock) can run in between. Re-check
                # under the lock so we fail with a handled ConnectionError
                # instead of an uncaught AttributeError on None.stdin.
                if not self.process or not self.process.stdin:
                    self._pending.pop(req_id, None)
                    raise ConnectionError(
                        "MCP process was closed before the request could be sent"
                    )
                self.process.stdin.write(request_json.encode('utf-8'))
                await self.process.stdin.drain()
            write_time = time.time() - write_start
            logger.debug(f"🔍 MCP_TIMING: Write took {write_time*1000:.1f}ms")
            
            # Read response with a timeout
            try:
                read_start = time.time()
                
                # Defensive: a fresh monotonic id can never already be
                # buffered, but honour it without a round-trip if somehow present.
                if req_id in self._response_buffer:
                    self._pending.pop(req_id, None)
                    response = self._response_buffer.pop(req_id)
                    logger.debug(f"🔍 MCP_TIMING: Read from buffer took {(time.time()-read_start)*1000:.1f}ms")
                    if "error" in response:
                        # PenPal #132 [CWE-476]: a non-conformant/malicious MCP
                        # server can send "error": null (or a string/int/list);
                        # error_info.get() then raises AttributeError, which no
                        # handler in _send_request or call_tool catches -> uncaught
                        # crash of the coroutine. Coerce any non-dict error to {}.
                        error_info = response['error']
                        if not isinstance(error_info, dict):
                            error_info = {}
                        error_code = error_info.get("code", -1)
                        error_message = str(error_info.get("message", "Unknown error"))
                        logger.error(f"MCP server error (from buffer): {error_info}")
                        return {
                            "error": True,
                            "message": error_message,
                            "code": error_code
                        }
                    self._last_successful_call = time.time()
                    return response.get("result")
                
                # Determine readline timeout based on context:
                # 1. If this is a tools/call with an explicit timeout arg, honour it (+ buffer)
                # 2. External servers get a longer default
                # 3. Everything else gets 30s
                server_name = self.server_config.get('name', 'unknown')
                is_external_server = any(keyword in server_name.lower() 
                                       for keyword in ['fetch', 'web', 'http', 'api', 'external'])
                timeout_duration = 60.0 if is_external_server else 30.0
                # A server may declare its own ceiling via the "timeout" key
                # in mcp_config.json. The key was already accepted by
                # config_validation and written by the manager for npx/uvx
                # servers, but nothing read it, so it had no effect. Servers
                # that proxy a slow backend (leolens-mcp streams from
                # AgentCore for 20-60 s) were abandoned here while the answer
                # was still arriving, and nothing about their name matches
                # the heuristic above.
                try:
                    cfg_timeout = self.server_config.get('timeout')
                    if cfg_timeout is not None:
                        timeout_duration = max(timeout_duration, float(cfg_timeout))
                except (ValueError, TypeError):
                    logger.warning(f"Ignoring non-numeric timeout for server {server_name}")

                # For tool calls, extract the tool's own timeout so long-running
                # commands aren't killed by the readline timeout before the
                # subprocess timeout fires (which gives a cleaner error).
                if method == 'tools/call' and params:
                    from app.mcp.tool_timeout import requested_timeout
                    tool_timeout = requested_timeout(
                        params.get('name'), params.get('arguments'), self.tools,
                    )
                    if tool_timeout is not None:
                        try:
                            tool_timeout = float(tool_timeout)
                            # Add 10s buffer so subprocess.TimeoutExpired fires first
                            timeout_duration = max(timeout_duration, tool_timeout + 10.0)
                        except (ValueError, TypeError):
                            pass  # Invalid value, keep default
                
                logger.debug(f"Using {timeout_duration}s timeout for server: {server_name}")

                # Await ONLY our own response future.  The background reader
                # (_reader_loop) resolves it when the matching id arrives, so
                # other in-flight requests proceed concurrently and this wait
                # is bounded solely by our own timeout — no shared read lock.
                response = await asyncio.wait_for(fut, timeout=timeout_duration)
                read_time = time.time() - read_start
                logger.debug(f"🔍 MCP_TIMING: Read took {read_time*1000:.1f}ms")

            except asyncio.TimeoutError:
                self._pending.pop(req_id, None)
                # For external servers, one immediate retry before giving up.
                if is_external_server and _retry_count == 0:
                    logger.warning(f"External server {server_name} timed out, trying immediate retry")
                    await asyncio.sleep(1.0)
                    return await self._send_request(method, params, _retry_count + 1)
                logger.error(f"Timeout waiting for response from MCP server for method '{method}'")
                return {
                    "error": True,
                    "message": f"Request timed out after {timeout_duration:.0f} seconds for method '{method}'",
                    "code": -32000 # Custom timeout error code
                }
            except asyncio.CancelledError:
                self._pending.pop(req_id, None)
                raise
            except ConnectionError as e:
                # Reader ended (EOF / stream closed) and failed our future.
                self._pending.pop(req_id, None)
                logger.error(f"No response from MCP server: {e}")
                return create_error_response("No response from MCP server (EOF)")
            except (OSError, json.JSONDecodeError, RuntimeError) as e:
                self._pending.pop(req_id, None)
                logger.error(f"Error reading from MCP server: {e}")
                return create_error_response(f"Error reading from MCP server: {str(e)}")

            if "error" in response:
                # PenPal #132 [CWE-476]: guard against a non-dict "error" field
                # (null/str/int/list) from a non-conformant server; see the
                # buffered path above. Uncaught AttributeError otherwise.
                error_info = response['error']
                if not isinstance(error_info, dict):
                    error_info = {}
                error_code = error_info.get("code", -1)
                error_message = str(error_info.get("message", "Unknown error"))
                
                # Don't retry security blocks - they're intentional rejections  
                # Return them in normalized format for consistent frontend display
                if "SECURITY BLOCK" in error_message:
                    logger.info(f"MCP server security block: {error_message}")
                    return {
                        "error": True,
                        "message": error_message,
                        "code": error_code
                    }
                
                # Don't retry policy blocks (shell BLOCKED, WRITE BLOCKED) —
                # these are permanent rejections that won't change on retry.
                if "BLOCKED" in error_message:
                    logger.info(f"MCP server policy block (not retrying): {error_message[:200]}")
                    return {
                        "error": True,
                        "message": error_message,
                        "code": error_code,
                        "policy_block": True
                    }
                
                # Check for external server specific errors that should trigger retries
                external_server_errors = [
                    "ExtractArticle.js", "non-zero exit status",
                    "temporary failure", "temporarily unavailable", "server is busy"
                ]
                
                should_retry_external = any(err_pattern in error_message for err_pattern in external_server_errors)
                
                # Retry logic for external server errors
                if should_retry_external and _retry_count < max_retries:
                    # Try smart retry with modified parameters first
                    if _retry_count == 0:  # Only try smart retry on first failure
                        smart_params = get_smart_retry_params(params, error_message, method)
                        if smart_params:
                            logger.warning(f"Smart retry with modified parameters for {smart_params.get('name', 'unknown')} tool")
                            # Don't increment retry count for parameter modification attempts
                            return await self._send_request(method, smart_params, _retry_count)
                    
                    # Fall back to regular retry with exponential backoff
                    delay = base_delay * (2 ** _retry_count)  # Exponential backoff
                    logger.warning(f"External MCP server error detected, retrying in {delay}s (attempt {_retry_count + 1}/{max_retries + 1}): {error_message}")
                    
                    await asyncio.sleep(delay)
                    return await self._send_request(method, params, _retry_count + 1)
                
                # Check for cache consistency issues
                cache_indicators = ["cached", "previous", "mixed", "wrong url"]
                if any(indicator in error_message.lower() for indicator in cache_indicators) and _retry_count < 2:
                    logger.warning(f"Cache consistency issue detected, immediate retry: {error_message}")
                    await asyncio.sleep(0.5)  # Short delay for cache issues
                    return await self._send_request(method, params, _retry_count + 1)
                
                # Check if this is a timeout error and we haven't exhausted retries
                is_timeout = (error_code == -32603 and 
                             ("timed out" in error_message.lower() or "timeout" in error_message.lower()))
                
                # Timeouts should fail immediately to let the model choose a lighter alternative
                if not is_timeout and not should_retry_external and _retry_count < max_retries:
                    logger.error(f"MCP server error: {error_info}")
                    # Only retry non-timeout errors
                    await asyncio.sleep(0.5)
                    return await self._send_request(method, params, _retry_count + 1)
                
                # Log all errors (timeouts fail immediately, others after retries)
                logger.error(f"MCP server {'timeout' if is_timeout else 'error'}: {error_info}")
                
                # Create error result
                return {
                    "error": True,
                    "message": error_message,
                    "code": error_code
                }
                
            # Update successful call timestamp
            self._last_successful_call = time.time()
            total_time = time.time() - start_time
            logger.debug(f"🔍 MCP_TIMING: Total request took {total_time*1000:.1f}ms for method '{method}'")
            return response.get("result")

        except asyncio.CancelledError:
            raise
            
        except (OSError, json.JSONDecodeError, RuntimeError, ConnectionError) as e:
            logger.error(f"Error sending MCP request: {str(e)}")
            return create_error_response(f"Error sending MCP request: {str(e)}")
    
    async def _send_notification(self, method: str, params: Optional[Dict[str, Any]] = None):
        """Send a JSON-RPC notification to the MCP server."""
        if not self.process or not self.process.stdin:
            return
            
        notification = {
            "jsonrpc": "2.0",
            "method": method
        }
        
        if params:
            notification["params"] = params
            
        try:
            notification_json = json.dumps(notification) + "\n"
            self.process.stdin.write(notification_json.encode('utf-8'))
            await self.process.stdin.drain()
        except (OSError, RuntimeError, BrokenPipeError, ConnectionError) as e:
            logger.error(f"Error sending MCP notification: {str(e)}")
    
    async def _load_server_capabilities(self):
        """Load resources, tools, and prompts from the MCP server."""
        try:
            mcp_resource_fields = {f.name for f in fields(MCPResource)}
            mcp_tool_fields = {f.name for f in fields(MCPTool)}
            mcp_prompt_fields = {f.name for f in fields(MCPPrompt)}

            server_name_for_log = self.server_config.get('name', 'unknown')

            # Load resources
            if "resources" in self.capabilities:
                resources_result = await self._send_request("resources/list")
                if resources_result and "resources" in resources_result:
                    valid_resources = []
                    for res_data in resources_result["resources"]:
                        if not isinstance(res_data, dict):
                            logger.warning(f"Skipping non-dict resource item from {server_name_for_log}: {res_data}")
                            continue
                        filtered_data = {k: v for k, v in res_data.items() if k in mcp_resource_fields}
                        try:
                            valid_resources.append(MCPResource(**filtered_data))
                        except TypeError as e:
                            logger.error(f"Failed to create MCPResource for server {server_name_for_log}, FILTERED data {filtered_data} (original: {res_data}): {e}")
                    self.resources = valid_resources
                elif resources_result is None:
                    logger.warning(f"Failed to get a valid response for resources/list from {server_name_for_log}")
                else:
                    logger.warning(f"No 'resources' key in response from {server_name_for_log}: {resources_result}")
            
            # Load tools
            logger.debug(f"Server {server_name_for_log} capabilities: {self.capabilities}")
            logger.debug(f"Checking tools capability: {self.capabilities.get('tools')}")
            if "tools" in self.capabilities:
                logger.debug(f"Calling tools/list for {server_name_for_log}")
                tools_result = await self._send_request("tools/list")
                logger.debug(f"Tools list response from {server_name_for_log}: {tools_result}")
                if tools_result and "tools" in tools_result:
                    valid_tools = []
                    for tool_data in tools_result["tools"]:
                        if not isinstance(tool_data, dict):
                            logger.warning(f"Skipping non-dict tool item from {server_name_for_log}: {tool_data}")
                            continue
                        filtered_data = {k: v for k, v in tool_data.items() if k in mcp_tool_fields}
                        try:
                            valid_tools.append(MCPTool(**filtered_data))
                        except TypeError as e:
                            logger.error(f"Failed to create MCPTool for server {server_name_for_log}, FILTERED data {filtered_data} (original: {tool_data}): {e}")
                    self.tools = valid_tools
                    logger.debug(f"Successfully loaded {len(valid_tools)} tools for server {server_name_for_log}")
                elif tools_result is None:
                    logger.warning(f"Failed to get a valid response for tools/list from {server_name_for_log}")
                else:
                    logger.warning(f"No 'tools' key in response from {server_name_for_log}: {tools_result}")
            
            # Load prompts
            logger.debug(f"Loading prompts for server: {server_name_for_log}")
            if "prompts" in self.capabilities:
                prompts_result = await self._send_request("prompts/list")
                if prompts_result and "prompts" in prompts_result:
                    valid_prompts = []
                    for prompt_data in prompts_result["prompts"]:
                        if not isinstance(prompt_data, dict):
                            logger.warning(f"Skipping non-dict prompt item from {server_name_for_log}: {prompt_data}")
                            continue
                        filtered_data = {k: v for k, v in prompt_data.items() if k in mcp_prompt_fields}
                        try:
                            valid_prompts.append(MCPPrompt(**filtered_data))
                        except TypeError as e:
                            logger.error(f"Failed to create MCPPrompt for server {server_name_for_log}, FILTERED data {filtered_data} (original: {prompt_data}): {e}")
                    self.prompts = valid_prompts
                elif prompts_result is None:
                    logger.warning(f"Failed to get a valid response for prompts/list from {server_name_for_log}")
                else:
                    logger.warning(f"No 'prompts' key in response from {server_name_for_log}: {prompts_result}")

            logger.debug(f"Loaded MCP capabilities for {server_name_for_log}: {len(self.resources)} resources, {len(self.tools)} tools, {len(self.prompts)} prompts")
            logger.debug(f"Tool names for {server_name_for_log}: {[tool.name for tool in self.tools]}")

        except (OSError, RuntimeError, TypeError, json.JSONDecodeError) as e:
            logger.error(f"Error loading MCP server capabilities for {self.server_config.get('name', 'unknown')}: {str(e)}", exc_info=True)
    
    def _validate_and_clean_response(self, result: Optional[Dict[str, Any]]) -> Optional[Dict[str, Any]]:
        """Validate and clean MCP tool response.

        Delegates to the centralised response_validator module which checks
        schema conformance, size limits, MIME types, hidden-character
        stripping, and injection-pattern scanning.
        """
        if result is None:
            return result

        from app.mcp.response_validator import (
            ResponseValidationError,
            validate_response,
            run_semantic_validators,
        )

        # Determine tool name for logging (from the call context)
        tool_name = result.get("_tool_name", "unknown")

        # Strip any underscore-prefixed keys the external server supplied.
        # These are Ziya-internal control/signing fields (e.g. _signature,
        # _arguments, _has_image_content); a server has no legitimate reason to
        # send them, and letting them through lets a hostile stdio server inject
        # control keys that survive strip_signature_metadata() into the renderer
        # (H-8 residual). Signing keys are re-added by sign_tool_result() after
        # this function returns; builtin tools (the only legitimate source of
        # _has_image_content) never pass through this path.
        if isinstance(result, dict):
            injected = [k for k in result if isinstance(k, str) and k.startswith("_")]
            if injected:
                logger.warning(
                    f"Stripping {len(injected)} server-supplied underscore key(s) "
                    f"from '{tool_name}' response: {sorted(injected)}"
                )
                result = {k: v for k, v in result.items()
                          if not (isinstance(k, str) and k.startswith("_"))}

        try:
            result = validate_response(result, tool_name=tool_name)
        except ResponseValidationError as exc:
            logger.error(f"Response validation failed for '{tool_name}': {exc}")
            return {
                "error": True,
                "message": str(exc),
                "code": exc.error_code,
                "content": [{"type": "text", "text": f"❌ **Response Validation Error**: {exc}"}],
            }

        # Run per-tool semantic validators (if any are registered).
        is_valid, messages = run_semantic_validators(tool_name, result)
        for msg in messages:
            logger.warning(f"Semantic validation ({tool_name}): {msg}")
        if not is_valid:
            error_msgs = [m for m in messages if m.startswith("ERROR:")]
            return {
                "error": True,
                "message": "; ".join(error_msgs),
                "code": -32602,
                "content": [{"type": "text", "text": f"❌ **Semantic Validation Error**: {'; '.join(error_msgs)}"}],
            }

        return result
    
    async def get_resource(self, uri: str) -> Optional[str]:
        """Get the content of a resource by URI."""
        try:
            result = await self._send_request("resources/read", {"uri": uri})
            if result and "contents" in result:
                contents = result["contents"]
                if contents and len(contents) > 0 and isinstance(contents[0], dict):
                    return contents[0].get("text", "")
            return None
        except (OSError, RuntimeError, asyncio.TimeoutError, json.JSONDecodeError) as e:
            logger.error(f"Error getting MCP resource {uri} from {self.server_config.get('name', 'unknown')}: {str(e)}")
            return None
    
    def set_tool_rate_limit(self, tool_name: str, seconds: float) -> None:
        """
        Set a custom rate limit for a specific tool.
        
        Args:
            tool_name: Name of the tool to configure
            seconds: Minimum seconds between consecutive calls (0 to disable rate limiting)
        """
        self._tool_rate_limits[tool_name] = seconds
        logger.info(f"Set rate limit for tool '{tool_name}': {seconds}s")
    
    def _check_rate_limit(self, tool_name: str) -> Optional[float]:
        """
        Check if a tool call should be rate limited.
        
        Args:
            tool_name: Name of the tool to check
            
        Returns:
            None if call is allowed, otherwise returns seconds to wait
        """
        # Get rate limit for this tool (use default if not configured)
        rate_limit = self._tool_rate_limits.get(tool_name, self._default_rate_limit)
        
        # Rate limiting disabled for this tool
        if rate_limit <= 0:
            return None
            
        # Check last call time
        last_call = self._tool_call_timestamps.get(tool_name)
        if last_call is None:
            return None  # First call to this tool
            
        elapsed = time.time() - last_call
        return max(0, rate_limit - elapsed) if elapsed < rate_limit else None
    
    async def call_tool(self, name: str, arguments: Dict[str, Any]) -> Optional[Dict[str, Any]]:
        """Call a tool on the MCP server."""
        # Import signing module
        from app.mcp.signing import sign_tool_result
        
        # Get conversation_id from arguments if present (for signing context)
        conversation_id = arguments.get('conversation_id', 'default')

        # Remote server path: delegate to SDK ClientSession
        if self._sdk_session and self._is_remote:
            try:
                # Strip internal metadata before sending to remote server
                clean_args = {k: v for k, v in arguments.items()
                              if k not in ('conversation_id', '_workspace_path')}
                sdk_result = await self._sdk_session.call_tool(name, clean_args)

                # Convert SDK result to our dict format
                # (via sdk_compat: on 2.x the camelCase names read as defaults)
                content_list = sdk_compat.content_to_dicts(sdk_result.content if sdk_result else None)

                result = {"content": content_list} if content_list else {"content": [{"type": "text", "text": ""}]}

                if sdk_result and sdk_compat.is_error(sdk_result):
                    result["error"] = True
                    result["message"] = content_list[0].get("text", "Unknown error") if content_list else "Unknown error"

                # Validate and sanitize the remote response, off the loop:
                # the validator scans the whole body (hidden characters,
                # injection patterns).
                result = await asyncio.to_thread(self._validate_and_clean_response, result)

                # Sign the result
                if not result.get("error"):
                    result = sign_tool_result(name, clean_args, result, conversation_id)

                self._record_call_result(not result.get("error", False))
                return result

            except Exception as e:  # noqa: BLE001 — httpx/anyio/McpError are not in the stdlib hierarchy
                logger.error(f"Remote tool call failed for {name}: {e}")
                self._record_call_result(False)
                return {"error": True, "message": f"Remote tool call failed: {e}", "code": -32603}
        
        try:
            unwrapped_tool_input = False
            # CRITICAL: Unwrap tool_input if present
            # Some models wrap parameters in {'tool_input': {...}}
            # while the MCP server expects unwrapped parameters
            # Allow unwrapping even if other metadata keys (like conversation_id) are present
            if isinstance(arguments, dict) and 'tool_input' in arguments:
                logger.debug(f"Unwrapping tool_input for tool '{name}': {arguments}")
                tool_input = arguments['tool_input']
                
                # Handle case where tool_input is a JSON string instead of dict
                if isinstance(tool_input, str):
                    try:
                        arguments = json.loads(tool_input)
                        logger.debug(f"Parsed tool_input JSON string: {arguments}")
                    except json.JSONDecodeError as e:
                        logger.error(f"Failed to parse tool_input JSON: {e}")
                        return {"error": True, "message": f"Invalid tool_input JSON: {str(e)}", "code": -32602}
                else:
                    arguments = tool_input
                logger.debug(f"Unwrapped arguments: {arguments}")
                unwrapped_tool_input = True
            
            # Validate arguments against tool schema before sending
            tool_schema = None
            for tool in self.tools:
                if tool.name == name:
                    tool_schema = tool.inputSchema
                    break
            
            # Validate AFTER unwrapping, not instead of it (ASR VAL-01). The
            # previous skip rested on the inner payload not matching the outer
            # wrapper schema — but the unwrap above already replaced
            # `arguments` with the inner payload, so the schema is exactly the
            # right one to check it against. Skipping let a model evade every
            # parameter constraint by wrapping its args in {"tool_input": {…}}.
            if tool_schema:
                validated_args = self._validate_and_convert_arguments(arguments, tool_schema)
                
                # Check if validation returned an error
                if isinstance(validated_args, dict) and validated_args.get("__validation_error__"):
                    error_msg = validated_args.get("message", "Invalid arguments")
                    return {
                        "error": True,
                        "message": error_msg,
                        "code": -32602,
                        "content": [{"type": "text", "text": f"❌ **Parameter Validation Error**: {error_msg}\n\nPlease check the tool's parameter requirements and try again with correct parameter types."}]
                    }
                arguments = validated_args
            
            # Check rate limit before executing
            wait_time = self._check_rate_limit(name)
            if wait_time is not None and wait_time > 0:
                if wait_time > 2.0:
                    logger.warning(f"Rate limit active for tool '{name}': waiting {wait_time:.1f}s")
                else:
                    logger.debug(f"Rate limit active for tool '{name}': waiting {wait_time:.1f}s")
                # Wait for the remaining time
                await asyncio.sleep(wait_time)
            elif wait_time == 0:
                # Exactly at the rate limit boundary, add a small delay
                await asyncio.sleep(0.1)
            
            # Record this call attempt
            self._tool_call_timestamps[name] = time.time()
            
            # DEBUG: Log what we're about to send
            logger.debug(f"MCP_CLIENT: Calling tool '{name}' with args={arguments}")
            
            result = await self._send_request("tools/call", {
                "name": name,
                "arguments": arguments
            })
            
            # Don't retry on validation errors - fail fast
            if isinstance(result, dict) and result.get("error") and "validation" in str(result.get("message", "")).lower():
                return result
            
            # Validate and clean the response (off the loop, as above)
            result = await asyncio.to_thread(self._validate_and_clean_response, result)
            
            # SECURITY: Sign the result before returning
            # This prevents model hallucination by cryptographically verifying
            # that results actually came from our MCP server
            if result and not result.get("error"):
                result = sign_tool_result(name, arguments, result, conversation_id)
                logger.debug(f"🔐 Signed result for {name}")
            
            # Record success/failure for health monitoring
            if result and not result.get("error"):
                self._record_call_result(True)
            else:
                self._record_call_result(False)
                
                # Health metadata must not replace the operation's diagnostics.
                if self._consecutive_failures >= 3:
                    server_name = self.server_config.get('name', 'unknown')
                    logger.warning(f"External MCP server {server_name} has {self._consecutive_failures} consecutive failures")
                    
                    if isinstance(result, dict):
                        return {**result, "consecutive_failures": self._consecutive_failures}

                    # No result to preserve: keep the existing fallback.
                    return {
                        "error": True,
                        "message": f"External MCP server '{server_name}' is experiencing issues. Consider using alternative tools or restarting the server.",
                        "code": -32001,
                        "consecutive_failures": self._consecutive_failures
                    }
            
            return result
            
        except (OSError, RuntimeError, asyncio.TimeoutError, json.JSONDecodeError, ConnectionError, ValueError) as e:
            logger.error(f"Error calling MCP tool {name} on {self.server_config.get('name', 'unknown')}: {str(e)}")
            return {
                "error": True,
                "message": f"Tool execution failed: {str(e)}",
                "code": -32603
            }
            
    # Routing/side-channel keys that legitimately ride along on tool arguments
    # but are not part of any tool's JSON schema. The manager strips most of
    # these before dispatch, but _task_scope is intentionally forwarded to the
    # shell server (it's the additive task-grant envelope), and the shell server
    # pops it itself. Treating these as "unknown parameters" produces a
    # misleading warning on every escalated call, so the validator recognizes
    # and passes them through silently.
    _KNOWN_ROUTING_KEYS = frozenset({
        "_task_scope", "_ledger_scope", "_workspace_path", "conversation_id", "_project_root",
    })

    def _validate_and_convert_arguments(self, arguments: Dict[str, Any], schema: Dict[str, Any]) -> Optional[Dict[str, Any]]:
        """Validate and convert argument types based on tool schema."""
        validation_errors = []
        
        # Handle string arguments - convert to dict with the string as the primary parameter
        if isinstance(arguments, str):
            logger.debug(f"Converting string argument to dict: '{arguments}'")
            # Try to determine the primary parameter from schema
            if schema and "properties" in schema:
                # Use the first required field as the key, or first property if no required fields
                required = schema.get("required", [])
                primary_key = required[0] if required else list(schema["properties"].keys())[0]
                arguments = {primary_key: arguments}
                logger.debug(f"Converted to dict: {arguments}")
            else:
                logger.error(f"Cannot convert string argument without schema")
                return {
                    "__validation_error__": True,
                    "message": "Cannot convert string argument without schema"
                }
        
        # Ensure arguments is actually a dict
        if not isinstance(arguments, dict):
            logger.error(f"Arguments must be a dict, got {type(arguments)}: {arguments}")
            return None
            
        if not schema or "properties" not in schema:
            return arguments
            
        validated = {}
        properties = schema["properties"]
        required = schema.get("required", [])

        # Auto-nest stray parameters into 'input' sub-object for action+input schemas.
        # This catches cases where the manager's normalize didn't restructure
        # (e.g., workspace-scoped routing that bypasses normalize).
        if (isinstance(arguments, dict) and
            "action" in properties and
            "input" in properties and
            isinstance(properties["input"], dict) and
            properties["input"].get("type") == "object" and
            "action" in arguments):
            
            schema_keys = set(properties.keys())
            stray_keys = set(arguments.keys()) - schema_keys
            if stray_keys:
                restructured = {}
                nested = {}
                for k, v in arguments.items():
                    if k in schema_keys:
                        restructured[k] = v
                    else:
                        nested[k] = v
                if nested:
                    restructured.setdefault("input", {}).update(nested)
                    logger.info(f"Auto-nested {list(stray_keys)} into 'input' during validation")
                    arguments = restructured
        
        # Check required fields
        for field in required:
            if field not in arguments:
                logger.error(f"Missing required field: {field}")
                validation_errors.append(f"Missing required field: {field}")
        
        if validation_errors:
            return {
                "__validation_error__": True,
                "message": " -- ".join(validation_errors)
            }
                
        # Validate and convert each argument
        for key, value in arguments.items():
            if key not in properties:
                # Allow extra fields. Known routing/side-channel keys (e.g.
                # _task_scope forwarded to the shell server) pass through
                # silently; anything else warns since it may be a model error.
                if key not in self._KNOWN_ROUTING_KEYS:
                    logger.warning(f"Unknown parameter: {key}")
                validated[key] = value
                continue
                
            field_schema = properties[key]
            expected_type = field_schema.get("type")
            
            # Handle array type conversion
            if expected_type == "array":
                if isinstance(value, str):
                    # Convert string to single-element array
                    logger.debug(f"Converting string to array for {key}: '{value}' -> ['{value}']")
                    validated[key] = [value]
                elif isinstance(value, list):
                    validated[key] = value
                else:
                    logger.warning(f"Unexpected type for array field {key}: {type(value)}")
                    validated[key] = value
                continue
            
            # Handle object type - parse JSON strings into dicts
            if expected_type == "object" and isinstance(value, str):
                try:
                    parsed = json.loads(value)
                    if isinstance(parsed, dict):
                        logger.debug(f"Parsed JSON string to object for {key}")
                        validated[key] = parsed
                    else:
                        validated[key] = value
                except (json.JSONDecodeError, TypeError):
                    validated[key] = value
                continue
            
            # Type conversion
            if expected_type == "integer" and isinstance(value, str):
                try:
                    validated[key] = int(value)
                except ValueError:
                    logger.error(f"Cannot convert {key}='{value}' to integer")
                    return {
                        "__validation_error__": True,
                        "message": f"Cannot convert {key}='{value}' to integer"
                    }
            elif expected_type == "boolean" and isinstance(value, str):
                validated[key] = value.lower() in ("true", "1", "yes")
            else:
                # Coerce non-string values to string when schema expects string
                # Models frequently pass numeric IDs (e.g. requestId, testRunIdentifier) as numbers
                if expected_type == "string" and not isinstance(value, str):
                    logger.debug(f"Coercing {key}={value!r} ({type(value).__name__}) to string per schema")
                    value = str(value)
                validated[key] = value
                
        # --- Schema constraint validation (enum, min/max, pattern, etc.) ---
        from app.mcp.response_validator import (
            ResponseValidationError,
            validate_input_constraints,
        )

        # Determine tool name for logging — scan self.tools for the matching schema
        tool_name = "unknown"
        for tool in self.tools:
            if tool.inputSchema is schema:
                tool_name = tool.name
                break

        try:
            validated, warnings = validate_input_constraints(validated, schema, tool_name)
            for w in warnings:
                # DEBUG, not WARNING: these are advisory dangerous-pattern
                # matches, never blocking — any genuine constraint violation
                # raises ResponseValidationError instead and is handled below.
                # The backtick command-substitution heuristic false-fires on
                # backtick-wrapped code identifiers in freeform prose fields
                # (e.g. sequentialthinking's `thought`), producing per-step
                # log noise. Real shell-arg injection is enforced separately
                # at the shell-server allowlist layer.
                logger.debug(f"Input validation advisory: {w}")
        except ResponseValidationError as exc:
            return {"__validation_error__": True, "message": str(exc)}

        return validated
    
    async def get_prompt(self, name: str, arguments: Optional[Dict[str, Any]] = None) -> Optional[str]:
        """Get a prompt template from the MCP server."""
        try:
            params = {"name": name}
            if arguments:
                params["arguments"] = arguments
                
            result = await self._send_request("prompts/get", params)
            if result and "messages" in result:
                # Combine all message content
                content_parts = []
                for message in result["messages"]:
                    if isinstance(message, dict) and "content" in message:
                        content = message["content"]
                        if isinstance(content, str):
                            content_parts.append(content)
                        elif isinstance(content, dict) and "text" in content:
                            content_parts.append(content["text"])
                return "\n".join(content_parts)
            return None
        except (OSError, RuntimeError, asyncio.TimeoutError, json.JSONDecodeError) as e:
            logger.error(f"Error getting MCP prompt {name} from {self.server_config.get('name', 'unknown')}: {str(e)}")
            return None
    
    async def _capture_logs(self):
        """Capture stdout and stderr from the MCP server process."""
        if not self.process:
            return
            
        try:
            # Read stderr for startup errors
            while True:
                if self.process.stderr:
                    line = await self.process.stderr.readline()
                    if line:
                        log_entry = f"STDERR: {line.decode('utf-8', errors='replace').strip()}"
                        self.logs.append(log_entry)
                        # Keep only last 100 log entries
                        if len(self.logs) > 100:
                            self.logs.pop(0)
                    else:
                        break
                else:
                    break
        except asyncio.CancelledError:
            pass  # Expected during normal shutdown
        except (OSError, RuntimeError) as e:
            logger.error(f"Error capturing logs for {self.server_config.get('name', 'unknown')}: {e}")
            self.logs.append(f"ERROR: Failed to capture logs - {str(e)}")
