import atexit
import logging
import os
import queue
import sys
import threading
from enum import Enum
from typing import Optional


# ── Off-loop log writing ────────────────────────────────────────────────────
#
# logging.StreamHandler writes to stderr inside the caller's thread.  The
# server's callers are mostly coroutines on the event loop, and stderr is a
# blocking fd: when its reader (a terminal, an ssh session, a pipe) stops
# draining, write(2) blocks and the loop serves nothing until it resumes.
# Five stall-watchdog dumps on 2026-11-22 all had the loop in
# StreamHandler.emit -> stream.write, from three unrelated logger.info calls.
#
# In server mode the handler therefore only formats the record and hands the
# text to one writer thread per process.  A stalled sink then delays log
# output, never a request.  The queue is bounded; when it is full, lines are
# dropped and the count is reported once the sink drains.
#
# ZIYA_LOG_SYNC=1 restores the plain synchronous handler.

LOG_QUEUE_MAX = 10000
EXIT_DRAIN_S = 2.0


class _LogWriter:
    """Owns the queue and the thread that performs the blocking writes."""

    def __init__(self, maxsize: int = LOG_QUEUE_MAX):
        self.q: "queue.Queue" = queue.Queue(maxsize=maxsize)
        self._dropped = 0
        self._dropped_lock = threading.Lock()
        self.thread = threading.Thread(target=self._run, name="ziya-log-writer", daemon=True)
        self.thread.start()

    def submit(self, stream, text: str) -> None:
        try:
            self.q.put_nowait((stream, text))
        except queue.Full:
            with self._dropped_lock:
                self._dropped += 1

    def _take_dropped(self) -> int:
        with self._dropped_lock:
            n, self._dropped = self._dropped, 0
        return n

    def _run(self) -> None:
        while True:
            item = self.q.get()
            if isinstance(item, threading.Event):  # drain marker
                item.set()
                continue
            stream, text = item
            try:
                stream.write(text)
                n = self._take_dropped()
                if n:
                    stream.write(f"ZIYA: WARNING  {n} log line(s) dropped: "
                                 f"the log output was not being read\n")
                stream.flush()
            except Exception:  # noqa: BLE001 -- closed/broken stream; keep writing the rest
                pass

    def drain(self, timeout: float) -> bool:
        """Wait until everything queued so far is written; False on timeout."""
        marker = threading.Event()
        try:
            self.q.put(marker, timeout=timeout)
        except queue.Full:
            return False
        return marker.wait(timeout)


_writer: Optional[_LogWriter] = None
_writer_lock = threading.Lock()


def _get_writer() -> _LogWriter:
    global _writer
    w = _writer
    if w is None:
        with _writer_lock:
            if _writer is None:
                _writer = _LogWriter()
            w = _writer
    return w


def drain_logs(timeout: float = EXIT_DRAIN_S) -> bool:
    """Block until queued log lines are written (tests, process exit)."""
    w = _writer
    return True if w is None else w.drain(timeout)


def _reset_writer_after_fork() -> None:
    # The writer thread does not exist in a forked child; start over lazily.
    global _writer, _writer_lock
    _writer = None
    _writer_lock = threading.Lock()


atexit.register(drain_logs)
if hasattr(os, "register_at_fork"):
    os.register_at_fork(after_in_child=_reset_writer_after_fork)


class OffLoopStreamHandler(logging.StreamHandler):
    """StreamHandler whose write happens on the log-writer thread."""

    def emit(self, record):
        try:
            text = self.format(record) + self.terminator
        except Exception:  # noqa: BLE001 -- same contract as StreamHandler.emit
            self.handleError(record)
            return
        _get_writer().submit(self.stream, text)

    def flush(self):
        # The writer thread flushes after each line.  logging.shutdown calls
        # this once per handler; the single exit drain is drain_logs (atexit).
        pass


def _log_sync() -> bool:
    return os.environ.get("ZIYA_LOG_SYNC", "").strip().lower() in ("1", "true", "yes", "on")


def _server_stream_handler() -> logging.Handler:
    return logging.StreamHandler() if _log_sync() else OffLoopStreamHandler()


def uvicorn_log_config() -> dict:
    """uvicorn's default logging config with its handlers written off-loop.

    ``uvicorn.Config`` runs ``logging.config.dictConfig`` with its own
    LOGGING_CONFIG, which puts a plain ``logging.StreamHandler`` on the
    ``uvicorn`` (stderr) and ``uvicorn.access`` (stdout) loggers with
    ``propagate: False``.  Those loggers never reach the off-loop handler
    above, so every access line is a synchronous write on the event loop --
    the stall class the writer thread was added for, through a side door
    (stall dump 2026-11-30: the loop in uvicorn's ``access_logger.info`` ->
    ``stream.write``, every other thread idle).

    Pass the result as ``log_config=`` so the same dictConfig installs this
    module's handler instead.  Formatters, levels and propagation are
    uvicorn's own; ``ZIYA_LOG_SYNC=1`` keeps the plain handler, as for the
    app loggers.
    """
    import copy
    from uvicorn.config import LOGGING_CONFIG
    config = copy.deepcopy(LOGGING_CONFIG)
    if not _log_sync():
        for handler in config["handlers"].values():
            if handler.get("class") == "logging.StreamHandler":
                handler["class"] = f"{__name__}.OffLoopStreamHandler"
    return config

class ZiyaMode(Enum):
    """Execution mode for Ziya application."""
    SERVER = "server"    # Full server mode with verbose logging
    CHAT = "chat"        # Interactive CLI mode with minimal logging


class ModeAwareLogger:
    """
    Logger that respects execution mode (server vs chat).
    
    In CHAT mode:
    - Suppresses DEBUG and most INFO logs
    - Only shows ERROR and WARNING to user
    - Internal operations remain silent
    
    In SERVER mode:
    - Shows all configured log levels
    - Full verbosity for debugging
    """
    
    def __init__(self, name: str, mode: Optional[ZiyaMode] = None):
        self._logger = logging.getLogger(name)
        self._mode = mode or self._detect_mode()
        self._configured = False
        self._last_checked_mode = None
    
    def _ensure_configured(self):
        """Lazy configuration - check mode each time to handle late ZIYA_MODE setting."""
        current_mode = self._detect_mode()
        
        # Reconfigure if mode changed or not yet configured
        if not self._configured or current_mode != self._last_checked_mode:
            self._logger.handlers.clear()
            self._logger.propagate = False
            
            if current_mode == ZiyaMode.CHAT:
                self._setup_chat_logging()
            else:
                self._setup_server_logging()
            
            self._configured = True
            self._last_checked_mode = current_mode
            self._mode = current_mode
    
    def _detect_mode(self) -> ZiyaMode:
        """Detect execution mode from environment."""
        mode_str = os.environ.get('ZIYA_MODE', 'server').lower()
        try:
            return ZiyaMode(mode_str)
        except ValueError:
            return ZiyaMode.SERVER
    
    def _setup_chat_logging(self):
        """Configure minimal logging for chat mode."""
        # Only show WARNING and above to console
        formatter = logging.Formatter("%(levelname)s: %(message)s")
        handler = logging.StreamHandler()
        handler.setFormatter(formatter)
        handler.setLevel(logging.WARNING)
        self._logger.addHandler(handler)
        self._logger.setLevel(logging.WARNING)
    
    def _setup_server_logging(self):
        """Configure full logging for server mode."""
        formatter = logging.Formatter("\033[35mZIYA\033[0m: %(levelname)-8s %(message)s")
        # Written off the calling thread: see "Off-loop log writing" above.
        handler = _server_stream_handler()
        handler.setFormatter(formatter)
        self._logger.addHandler(handler)
        
        # Set level from environment or default to INFO
        level = os.environ.get('ZIYA_LOG_LEVEL', 'INFO').upper()
        self._logger.setLevel(level)
    
    # Delegate all logging methods to internal logger
    def debug(self, msg, *args, **kwargs):
        self._ensure_configured()
        self._logger.debug(msg, *args, **kwargs)
    
    def info(self, msg, *args, **kwargs):
        self._ensure_configured()
        self._logger.info(msg, *args, **kwargs)
    
    def warning(self, msg, *args, **kwargs):
        self._ensure_configured()
        self._logger.warning(msg, *args, **kwargs)
    
    def error(self, msg, *args, **kwargs):
        self._ensure_configured()
        self._logger.error(msg, *args, **kwargs)
    
    def exception(self, msg, *args, **kwargs):
        self._ensure_configured()
        self._logger.exception(msg, *args, **kwargs)
    
    def critical(self, msg, *args, **kwargs):
        self._ensure_configured()
        self._logger.critical(msg, *args, **kwargs)
    
    def isEnabledFor(self, level) -> bool:
        """Whether *level* would be emitted, mirroring logging.Logger.

        Without this delegate a caller cannot cheaply ask whether a debug
        message is wanted, so expensive arguments (json.dumps of a payload,
        a joined traceback) end up built unconditionally inside f-strings and
        then discarded.  Any code holding a stdlib logger can already make
        this check; wrapping the logger hid it.
        """
        self._ensure_configured()
        return self._logger.isEnabledFor(level)

    @property
    def mode(self) -> ZiyaMode:
        """Get current execution mode."""
        return self._mode


def get_logger():
    """Get a mode-aware logger instance."""
    return ModeAwareLogger(__name__)


def get_mode_aware_logger(name: str) -> ModeAwareLogger:
    """
    Get a mode-aware logger for a specific module.
    
    Usage:
        logger = get_mode_aware_logger(__name__)
        logger.info("This will be suppressed in chat mode")
        logger.error("This will always show")
    """
    return ModeAwareLogger(name)

def configure_third_party_logging():
   """Suppress verbose logging from third-party libraries"""
   # Suppress asyncio errors
   logging.getLogger('asyncio').setLevel(logging.CRITICAL)
   
   # Suppress uvicorn access logs unless debug mode
   mode = os.environ.get('ZIYA_MODE', 'server').lower()
   log_level = os.environ.get('ZIYA_LOG_LEVEL', 'INFO').upper()
   
   if mode == 'chat' or log_level != 'DEBUG':
       logging.getLogger('uvicorn.access').setLevel(logging.WARNING)
       logging.getLogger('uvicorn.error').setLevel(logging.WARNING)
   
   # Suppress boto3/botocore debug logs
   logging.getLogger('boto3').setLevel(logging.WARNING)
   logging.getLogger('botocore').setLevel(logging.WARNING)
   logging.getLogger('urllib3').setLevel(logging.WARNING)
   
   # In chat mode, suppress all INFO logs from app modules
   if mode == 'chat':
       logging.getLogger('app').setLevel(logging.WARNING)
       logging.getLogger('app.mcp').setLevel(logging.WARNING)
       logging.getLogger('app.agents').setLevel(logging.WARNING)
       logging.getLogger('app.streaming_tool_executor').setLevel(logging.WARNING)
       # But allow ERROR messages to pass through
       for handler in logging.root.handlers:
           handler.setLevel(logging.WARNING)

logger = get_logger()
configure_third_party_logging()
