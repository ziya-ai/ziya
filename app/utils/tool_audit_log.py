"""
MCP Tool Execution Audit Log.

Writes a structured, append-only log of every tool invocation so that
post-hoc forensic analysis is possible.  The log lives under
~/.ziya/audit/ and rotates daily.

Enabled by default; disable with ZIYA_DISABLE_AUDIT_LOG=1.

Each entry records (aligned with SEL §5.1.4):
  - eventTime      — ISO-8601 UTC timestamp
  - eventName      — tool name (= the action requested)
  - userIdentity   — OS-level user running the process
  - principalType  — always "LocalUser" for localhost
  - sourceHostname — machine hostname
  - args           — argument summary (truncated to prevent log bloat)
  - status         — ok | error | timeout | refused | skipped | stopped | cancelled
  - conv           — legacy 12-character conversation prefix
  - conversation_id — full conversation identifier
  - tool_use_id    — exact invocation identifier, null when unavailable
  - verified       — HMAC verification status (true / false / null)
  - error          — error message if status=error
  - ms             — execution duration in milliseconds

References:
  - Amazon Security Event Logging Standard §5.1.4
  - Aristotle SDO-183 (hidden character smuggling audit trail)
"""

import asyncio
import atexit
import getpass
import json
import os
import queue
import socket
import threading
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, Optional

from app.utils.logging_utils import logger

_LOG_DIR: Optional[Path] = None
_DISABLED = os.environ.get("ZIYA_DISABLE_AUDIT_LOG", "").lower() in ("1", "true", "yes")

_HOSTNAME: Optional[str] = None
_USERNAME: Optional[str] = None


def _get_hostname() -> str:
    """Cache and return the machine hostname."""
    global _HOSTNAME
    if _HOSTNAME is None:
        try:
            _HOSTNAME = socket.gethostname()
        except Exception:
            _HOSTNAME = "unknown"
    return _HOSTNAME


def _get_username() -> str:
    """Cache and return the OS-level username."""
    global _USERNAME
    if _USERNAME is None:
        try:
            _USERNAME = getpass.getuser()
        except Exception:
            _USERNAME = "unknown"
    return _USERNAME


def _ensure_log_dir() -> Optional[Path]:
    """Lazily create and return the audit log directory."""
    global _LOG_DIR
    if _DISABLED:
        return None
    if _LOG_DIR is None:
        try:
            from app.utils.paths import get_ziya_home
            _LOG_DIR = Path(get_ziya_home()) / "audit"
            _LOG_DIR.mkdir(parents=True, exist_ok=True)
            # Restrict directory permissions to owner-only (SEL §5.2.1.1)
            try:
                os.chmod(_LOG_DIR, 0o700)
            except OSError:
                pass  # Best-effort on platforms that don't support chmod
        except Exception as e:
            logger.warning(f"Audit log directory creation failed: {e}")
            return None
    return _LOG_DIR


# Entries logged from the event loop are written by one thread, in the order
# they were logged.  Written on the loop, each entry was an open, a write, a
# close and a chmod, and every one of those gives up the GIL: with other
# threads busy the loop waited to get it back (stall reports of December
# 2026: five with the loop in log_tool_execution, one after 26 CPU-seconds).
# A caller that is not on an event loop writes directly, as before.
_queue: "queue.SimpleQueue" = queue.SimpleQueue()
_writer: Optional[threading.Thread] = None
_writer_lock = threading.Lock()


def _write_line(path: Path, line: str) -> None:
    """Append one entry; the file is owner-only (SEL §5.2.1.1).  Never raises."""
    try:
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
        try:
            os.write(fd, line.encode("utf-8"))
        finally:
            os.close(fd)
        try:
            os.chmod(path, 0o600)
        except OSError:
            pass  # Best-effort
    except Exception:
        pass  # Audit logging must never break the main flow


def _drain() -> None:
    while True:
        item = _queue.get()
        if isinstance(item, threading.Event):
            item.set()               # flush(): everything before it is written
        else:
            _write_line(*item)


def _append(path: Path, line: str) -> None:
    global _writer
    try:
        asyncio.get_running_loop()
    except RuntimeError:
        _write_line(path, line)
        return
    if _writer is None or not _writer.is_alive():
        with _writer_lock:
            if _writer is None or not _writer.is_alive():
                _writer = threading.Thread(target=_drain, name="ziya-audit-writer", daemon=True)
                _writer.start()
    _queue.put((path, line))


def flush(timeout: float = 5.0) -> bool:
    """Wait until every entry logged so far is in its file.  Registered at
    exit; a reader that needs the file to be current calls it first."""
    writer = _writer
    if writer is None or not writer.is_alive():
        return True
    done = threading.Event()
    _queue.put(done)
    return done.wait(timeout)


atexit.register(flush)


# Characters of a value examined for credentials before it is cut for the log.
_REDACT_WINDOW = 4000


def _redact(text: str) -> str:
    """``text`` without the credential shapes app/shadow/redaction.py knows.

    This log is plaintext and is not pruned, so a token in a command line or
    a URL would otherwise stay in it.  The command-line ``-pSECRET`` rule is
    not applied: it would also rewrite ``mkdir -pv`` and ``cp -pR``.  Never
    raises."""
    try:
        from app.shadow.redaction import redact_text
        return redact_text(text)
    except Exception:
        return text


def log_tool_execution(
    tool_name: str,
    args: Dict[str, Any],
    result_status: str = "ok",
    conversation_id: str = "",
    verified: Optional[bool] = None,
    error_message: str = "",
    duration_ms: float = 0,
    context_snapshot: Optional[Dict[str, Any]] = None,
    tool_use_id: Optional[str] = None,
) -> None:
    """Append a single audit entry.

    This function is designed to be safe to call in any context:
    - Never raises exceptions (catches internally)
    - Truncates large values to prevent log bloat
    - Strips internal args (prefixed with _) from the log

    context_snapshot (NF-006/008): optional co-presence record —
    {active_memory_ids, recent_tool_result_ids, relation} — of what was in
    the context window when this call fired.  Correlation, not causation
    (see audit_context.build_context_snapshot).  Omitted when None.
    """
    log_dir = _ensure_log_dir()
    if log_dir is None:
        return
    try:
        today = datetime.now(timezone.utc).strftime("%Y-%m-%d")
        log_file = log_dir / f"tool_audit_{today}.jsonl"

        # Truncate large argument values to keep log entries bounded
        safe_args = {}
        for k, v in (args or {}).items():
            if k.startswith("_"):
                continue  # Skip internal params like _workspace_path
            s = _redact(str(v)[:_REDACT_WINDOW])
            safe_args[k] = s[:500] if len(s) > 500 else s

        entry = {
            "eventTime": datetime.now(timezone.utc).isoformat(),
            "eventName": tool_name,
            "userIdentity": _get_username(),
            "principalType": "LocalUser",
            "sourceHostname": _get_hostname(),
            "args": safe_args,
            "status": result_status,
            "conv": conversation_id[:12] if conversation_id else "",
            "conversation_id": conversation_id or "",
            "tool_use_id": tool_use_id,
            "verified": verified,
            "error": _redact(error_message[:_REDACT_WINDOW])[:200] if error_message else "",
            "ms": round(duration_ms, 1),
        }
        # NF-006/008: attach co-presence snapshot only when capture is enabled.
        if context_snapshot:
            entry["context"] = context_snapshot

        _append(log_file, json.dumps(entry, default=str) + "\n")
    except Exception:
        pass  # Audit logging must never break the main flow


def log_security_event(
    event_name: str,
    source_tool: str = "unknown",
    details: Optional[Dict[str, Any]] = None,
) -> None:
    """Append a single security-detection event to the audit trail.

    Unlike ``log_tool_execution`` (which records *what tool ran*), this
    records *what defensive control fired* — e.g. hidden-character
    stripping or an injection-pattern match.  Events are written to a
    dedicated ``security_<date>.jsonl`` file in the same ~/.ziya/audit/
    directory so defenders can query injection attempts in isolation
    from general tool-execution noise (NF-009).

    Same operational contract as ``log_tool_execution``:
    - Never raises (catches internally)
    - Truncates large values to keep entries bounded
    - Restricts the file to owner-only (0600)

    Args:
        event_name:  Short machine-readable event id, e.g.
                     "hidden_chars_stripped" or "injection_pattern_detected".
        source_tool: Name of the tool whose output triggered the control.
        details:     Optional structured context (char class, count,
                     matched pattern, etc.). String values are truncated.
    """
    log_dir = _ensure_log_dir()
    if log_dir is None:
        return
    try:
        today = datetime.now(timezone.utc).strftime("%Y-%m-%d")
        log_file = log_dir / f"security_{today}.jsonl"

        # Bound detail values so a large matched span can't bloat the log.
        safe_details: Dict[str, Any] = {}
        for k, v in (details or {}).items():
            if isinstance(v, str):
                safe_details[k] = v[:500] if len(v) > 500 else v
            else:
                safe_details[k] = v

        entry = {
            "eventTime": datetime.now(timezone.utc).isoformat(),
            "eventCategory": "security",
            "eventName": event_name,
            "userIdentity": _get_username(),
            "principalType": "LocalUser",
            "sourceHostname": _get_hostname(),
            "sourceTool": source_tool,
            "details": safe_details,
        }

        _append(log_file, json.dumps(entry, default=str) + "\n")
    except Exception:
        pass  # Audit logging must never break the main flow
