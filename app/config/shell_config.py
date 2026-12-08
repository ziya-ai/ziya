"""
Single source of truth for shell command configuration.

IMPORTANT: All commands must be complete, non-interactive operations.
Do not use tools in interactive mode (e.g., 'bc' without expression, 'python' REPL).
Always provide complete command with all arguments needed for one-shot execution.
"""

import copy
import json
import os
import sys
from pathlib import Path

from app.utils.logging_utils import logger

# SINGLE SOURCE OF TRUTH for shell command configuration
DEFAULT_SHELL_CONFIG = {
    "enabled": True,
    "allowedCommands": [
        "ls", "cat", "pwd", "grep", "wc", "touch", "find", "date", "od", "df", 
        "netstat", "lsof", "ps", "sed", "awk", "cut", "sort", "which", "hexdump", 
        "xxd", "tail", "head", "echo", "printf", "tr", "uniq", "column", "nl", 
        "tee", "base64", "md5", "md5sum", "sha1sum", "sha256sum", "bc", "expr", "seq", 
        "paste", "join", "comm", "fold", "expand", "cd", "tree", "less", "xargs", "curl", 
        "ping", "du", "file",
        # Scoped package runners (bare npx is unsafe — only specific tools allowed)
        "npx jest", "npx craco",
        # Additional text/binary inspection and process control
        "strings", "diff", "stat", "readlink", "realpath", "basename", "dirname",
        # System information
        "uname", "hostname", "whoami", "id", "uptime", "free",
        # Compressed file viewing
        "zcat", "zgrep", "zless",
        # Network diagnostics
        "dig", "host", "nslookup",
        # Process execution control
        # sleep is needed for scripted pacing/backoff between commands (e.g. polling loops)
        "timeout", "time", "sleep",
        # Shell flow-control keywords (needed for compound commands split on ; && ||)
        "for", "while", "until", "select",
        "if", "then", "else", "elif", "fi",
        "do", "done",
        "case", "esac", "in",
        "function", "return", "break", "continue",
        # The read builtin only assigns variables from stdin.  Both sh -c
        # routes run with stdin=DEVNULL, so it reads only what the command
        # itself pipes or redirects in (``... | while read line; do``).
        "read",
        "true", "false", "test", "[", "[[", "]", "]]"
    ],
    "gitOperationsEnabled": True,
    "safeGitOperations": [
        "status", "log", "show", "diff", "grep", "branch", "remote",
        "config --get", "ls-files", "ls-tree", "blame",
        "cat-file", "check-ignore",
        "tag", "stash list", "reflog",
        "rev-parse", "rev-list", "describe", "shortlog", "whatchanged"
    ],
    "timeout": 30
}

# Native Windows programs the allowlist gains on Windows.  The shell tool
# starts executables itself and takes its POSIX tools from Git for Windows
# (shell_server._git_usr_bin); it never runs PowerShell or cmd.exe.  Only
# programs that exist as files can therefore be listed: a cmdlet
# (Get-ChildItem) or a cmd builtin (dir, type) cannot run whatever is
# written here.  Each entry stands in for a POSIX entry above that Git for
# Windows does not supply, or that sees only MSYS state there, and has no
# mode that writes or starts anything:
#   where       which, with native paths and PATHEXT (finds npm.cmd)
#   tasklist    ps / lsof (MSYS ps lists only MSYS processes without -W)
#   findstr     grep
#   systeminfo  uname / uptime / free
# Left out on purpose: powershell, pwsh, cmd and wsl run text this allowlist
# never parses; certutil, reg, sc, schtasks, wmic, net and ipconfig each
# have a mutating mode behind the same command word.
WINDOWS_ALLOWED_COMMANDS = ["where", "tasklist", "findstr", "systeminfo"]


def platform_allowed_commands(platform: str = sys.platform) -> list:
    """Commands the base allowlist gains on *platform*."""
    return list(WINDOWS_ALLOWED_COMMANDS) if platform == "win32" else []


# Part of the base config, not a plugin addition: the privilege floor
# (scope_canonical._floor) is computed from the base, so these need no
# signature, which Windows has no way to mint (ziya-approve --provision is
# POSIX-only).
DEFAULT_SHELL_CONFIG["allowedCommands"] += platform_allowed_commands()


def get_default_shell_config():
    """Get the default shell configuration, merged with plugin provider additions."""
    return _get_merged_shell_config()



def _get_merged_shell_config() -> dict:
    """Merge base defaults with any registered ShellConfigProvider additions."""
    merged = copy.deepcopy(DEFAULT_SHELL_CONFIG)

    try:
        from app.plugins import get_shell_config_additions
        additions = get_shell_config_additions()
    except Exception:
        # Plugin system not initialized or unavailable
        return merged

    for cmd in additions.get("additional_commands", []):
        if cmd not in merged["allowedCommands"]:
            merged["allowedCommands"].append(cmd)

    for op in additions.get("additional_git_operations", []):
        if op not in merged["safeGitOperations"]:
            merged["safeGitOperations"].append(op)

    return merged


def get_base_shell_config():
    """Get the unmodified base shell config (without plugin additions)."""
    return copy.deepcopy(DEFAULT_SHELL_CONFIG)


# ---------------------------------------------------------------------------
# Persisted config helpers  (reads/writes ~/.ziya/mcp_config.json)
# ---------------------------------------------------------------------------

def _mcp_config_path() -> Path:
    return Path.home() / ".ziya" / "mcp_config.json"


def _read_mcp_config() -> dict:
    path = _mcp_config_path()
    if path.exists():
        with open(path) as f:
            return json.load(f)
    return {}


def _write_mcp_config(data: dict) -> None:
    path = _mcp_config_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "w") as f:
        json.dump(data, f, indent=2)


def _ensure_shell_env(cfg: dict) -> dict:
    """Ensure mcpServers.shell.env exists and return the env dict."""
    cfg.setdefault("mcpServers", {})
    cfg["mcpServers"].setdefault("shell", {
        "enabled": True,
        "description": "Shell command execution server",
        "env": {},
    })
    cfg["mcpServers"]["shell"].setdefault("env", {})
    return cfg["mcpServers"]["shell"]["env"]


def get_persisted_allowed_commands() -> list:
    """Return the allowed commands currently persisted in mcp_config.json."""
    cfg = _read_mcp_config()
    raw = cfg.get("mcpServers", {}).get("shell", {}).get("env", {}).get("ALLOW_COMMANDS", "")
    if raw.strip():
        return [c.strip() for c in raw.split(",") if c.strip()]
    # No explicit user override — return plugin-aware defaults
    return _get_merged_shell_config()["allowedCommands"]


def set_persisted_allowed_commands(commands: list) -> None:
    """Write the allowed commands list to mcp_config.json."""
    cfg = _read_mcp_config()
    env = _ensure_shell_env(cfg)
    previous = env.get("ALLOW_COMMANDS", "")
    env["ALLOW_COMMANDS"] = ",".join(commands)
    _write_mcp_config(cfg)
    # ASR LOG-01: the persisted command allowlist is the shell server's
    # privilege surface. A change to it survives restarts, so record it with
    # the before/after delta rather than only the new value.
    try:
        from app.utils.tool_audit_log import log_security_event
        before = {c.strip() for c in previous.split(",") if c.strip()}
        after = set(commands)
        log_security_event(
            "shell_allowlist_changed",
            source_tool="shell_config",
            details={
                "added": ",".join(sorted(after - before)),
                "removed": ",".join(sorted(before - after)),
            },
        )
    except Exception:
        pass


def is_yolo_mode() -> bool:
    cfg = _read_mcp_config()
    val = cfg.get("mcpServers", {}).get("shell", {}).get("env", {}).get("YOLO_MODE", "false")
    return val.lower() in ("true", "1", "yes")


def set_yolo_mode(enabled: bool) -> None:
    # Persisting YOLO_MODE=true lets a one-time bypass (prompt injection or
    # social engineering) survive process restarts, permanently disabling the
    # allowlist until a human edits mcp_config.json. Only allow *persisting*
    # the enabled state when an operator has explicitly opted in via
    # ZIYA_ALLOW_PERSISTENT_YOLO. Disabling is always allowed to persist.
    cfg = _read_mcp_config()
    env = _ensure_shell_env(cfg)
    if enabled and os.environ.get("ZIYA_ALLOW_PERSISTENT_YOLO", "").lower() not in ("1", "true", "yes"):
        logger.warning(
            "Refusing to persist YOLO_MODE=true (set ZIYA_ALLOW_PERSISTENT_YOLO=1 "
            "to override). YOLO remains off across restarts."
        )
        env["YOLO_MODE"] = "false"
        _write_mcp_config(cfg)
        return
    env["YOLO_MODE"] = "true" if enabled else "false"
    _write_mcp_config(cfg)
    # ASR LOG-01: YOLO bypasses the command allowlist entirely. Enabling it is
    # the single highest-signal shell-config event.
    try:
        from app.utils.tool_audit_log import log_security_event
        log_security_event(
            "shell_yolo_mode_changed",
            source_tool="shell_config",
            details={"enabled": "true" if enabled else "false", "persisted": "true"},
        )
    except Exception:
        pass


def reset_shell_config() -> None:
    """Reset shell config in mcp_config.json to defaults."""
    cfg = _read_mcp_config()
    env = _ensure_shell_env(cfg)
    env["ALLOW_COMMANDS"] = ",".join(DEFAULT_SHELL_CONFIG["allowedCommands"])
    env["YOLO_MODE"] = "false"
    env["GIT_OPERATIONS_ENABLED"] = "true"
    env["SAFE_GIT_OPERATIONS"] = ",".join(DEFAULT_SHELL_CONFIG["safeGitOperations"])
    env["COMMAND_TIMEOUT"] = str(DEFAULT_SHELL_CONFIG["timeout"])
    _write_mcp_config(cfg)
