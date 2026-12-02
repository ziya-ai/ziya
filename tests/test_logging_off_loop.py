"""
Server-mode logging must not block the caller when the log sink stops draining.

2026-11-22: five stall-watchdog dumps ("event loop did not run a callback
within 4s") all had the event loop in logging.StreamHandler.emit ->
stream.write, reached from three unrelated logger.info calls
(bedrock._build_request_body MSG_STRUCT / BODY_CENSUS, streaming_tool_executor).
stderr is a blocking fd; while its reader was not draining, every request
waited on a log line.

The handler now hands formatted text to a writer thread
(app/utils/logging_utils.py).  These tests drive the real ModeAwareLogger with
its handler's stream replaced by one whose write() blocks.  The first test
hangs the logging call (and fails) against the plain StreamHandler.
"""
import asyncio
import logging
import threading
import time

import pytest

from app.utils import logging_utils as lu


class BlockingStream:
    """write() blocks until release() -- a terminal that stopped reading."""

    def __init__(self):
        self.gate = threading.Event()
        self.entered = threading.Event()
        self.lines = []

    def write(self, text):
        self.entered.set()
        self.gate.wait(10)
        self.lines.append(text)

    def flush(self):
        pass

    def release(self):
        self.gate.set()


@pytest.fixture
def server_logger(monkeypatch):
    monkeypatch.setenv("ZIYA_MODE", "server")
    monkeypatch.setenv("ZIYA_LOG_LEVEL", "INFO")
    monkeypatch.delenv("ZIYA_LOG_SYNC", raising=False)
    monkeypatch.setattr(lu, "_writer", None)  # a writer of this test's own
    lg = lu.ModeAwareLogger(f"test.offloop.{time.monotonic_ns()}")
    lg._ensure_configured()
    (handler,) = lg._logger.handlers
    stream = BlockingStream()
    handler.stream = stream
    yield lg, handler, stream
    stream.release()
    lu.drain_logs(5)


def _call_with_deadline(fn, seconds=2.0):
    t = threading.Thread(target=fn, daemon=True)
    t.start()
    t.join(seconds)
    return not t.is_alive()


def test_server_mode_installs_the_off_loop_handler(server_logger):
    _, handler, _ = server_logger
    assert isinstance(handler, lu.OffLoopStreamHandler)


def test_logging_returns_while_the_sink_is_blocked(server_logger):
    lg, _, stream = server_logger
    assert _call_with_deadline(lambda: lg.info("first")), \
        "logger.info blocked on the stream write"
    assert stream.entered.wait(2), "the writer thread never reached the stream"
    # Sink still stuck: further calls return too, and nothing is written yet.
    assert _call_with_deadline(lambda: [lg.info("n=%d", i) for i in range(50)])
    assert stream.lines == []
    stream.release()
    assert lu.drain_logs(5)
    assert len(stream.lines) == 51
    assert stream.lines[0].endswith("first\n") and "ZIYA" in stream.lines[0]
    assert "INFO" in stream.lines[0]
    # Order is the order of the calls.
    assert [l.rsplit("n=", 1)[1].strip() for l in stream.lines[1:]] == [str(i) for i in range(50)]


def test_event_loop_keeps_running_while_the_sink_is_blocked(server_logger):
    lg, _, stream = server_logger

    async def main():
        ticks = 0
        lg.info("from a coroutine")
        t0 = time.monotonic()
        while time.monotonic() - t0 < 0.3:
            await asyncio.sleep(0.01)
            ticks += 1
        return ticks

    result = {}
    assert _call_with_deadline(lambda: result.setdefault("ticks", asyncio.run(main())), 5)
    assert result["ticks"] >= 10
    assert stream.lines == []  # the write really was blocked throughout


def test_exception_text_is_formatted_before_queueing(server_logger):
    lg, _, stream = server_logger
    stream.release()
    try:
        raise ValueError("boom-42")
    except ValueError:
        lg.exception("failed")
    assert lu.drain_logs(5)
    text = "".join(stream.lines)
    assert "failed" in text and "ValueError: boom-42" in text and "Traceback" in text


def test_full_queue_drops_and_reports_instead_of_blocking(server_logger, monkeypatch):
    lg, _, stream = server_logger
    monkeypatch.setattr(lu, "_writer", lu._LogWriter(maxsize=5))
    lg.info("head")
    assert stream.entered.wait(2)          # writer holds "head", queue is empty
    assert _call_with_deadline(lambda: [lg.info("x%d", i) for i in range(30)])
    stream.release()
    assert lu.drain_logs(5)
    lg.info("after")                        # the next write carries the count
    assert lu.drain_logs(5)
    text = "".join(stream.lines)
    assert "x0" in text and "after" in text
    assert "25 log line(s) dropped" in text
    assert text.count("\n") == 1 + 5 + 1 + 1  # head, 5 queued, notice, after


def test_handler_level_set_by_cli_is_respected(server_logger):
    """cli.py lowers handler levels on existing loggers; the subclass obeys."""
    lg, handler, stream = server_logger
    stream.release()
    handler.setLevel(logging.WARNING)
    lg.info("quiet")
    lg.warning("loud")
    assert lu.drain_logs(5)
    text = "".join(stream.lines)
    assert "loud" in text and "quiet" not in text


def test_sync_opt_out(monkeypatch):
    monkeypatch.setenv("ZIYA_MODE", "server")
    monkeypatch.setenv("ZIYA_LOG_SYNC", "1")
    lg = lu.ModeAwareLogger(f"test.offloop.sync.{time.monotonic_ns()}")
    lg._ensure_configured()
    (handler,) = lg._logger.handlers
    assert type(handler) is logging.StreamHandler


def test_chat_mode_is_unchanged(monkeypatch):
    monkeypatch.setenv("ZIYA_MODE", "chat")
    lg = lu.ModeAwareLogger(f"test.offloop.chat.{time.monotonic_ns()}")
    lg._ensure_configured()
    (handler,) = lg._logger.handlers
    assert type(handler) is logging.StreamHandler


def test_fork_reset_starts_a_fresh_writer(monkeypatch):
    monkeypatch.setattr(lu, "_writer", lu._LogWriter())
    lu._reset_writer_after_fork()
    assert lu._writer is None
    assert lu._get_writer().thread.is_alive()


# ── uvicorn's own loggers ──────────────────────────────────────────────────
#
# 2026-11-30 stall dump: one stall, the event loop in uvicorn's
# access_logger.info -> logging.StreamHandler.emit -> stream.write, every
# other thread idle.  uvicorn.Config installs its own StreamHandlers on the
# non-propagating ``uvicorn`` and ``uvicorn.access`` loggers, so the writer
# thread above never saw those lines.

UVICORN_LOGGERS = ("uvicorn", "uvicorn.access", "uvicorn.error")


@pytest.fixture
def uvicorn_loggers():
    saved = {n: (logging.getLogger(n).handlers[:], logging.getLogger(n).level,
                 logging.getLogger(n).propagate) for n in UVICORN_LOGGERS}
    yield
    for n, (handlers, level, propagate) in saved.items():
        lg = logging.getLogger(n)
        lg.handlers[:] = handlers
        lg.setLevel(level)
        lg.propagate = propagate


async def _asgi(scope, receive, send):  # the app is not run; Config only needs one
    pass


def _configure(monkeypatch, **kw):
    import uvicorn
    monkeypatch.setattr(lu, "_writer", None)
    uvicorn.Config(_asgi, **kw)          # __init__ runs dictConfig
    return logging.getLogger("uvicorn.access"), logging.getLogger("uvicorn")


def test_uvicorn_default_config_installs_blocking_handlers(uvicorn_loggers, monkeypatch):
    """The bug, certified: uvicorn's default puts a plain StreamHandler on a
    logger that does not propagate to anything of ours."""
    access, main = _configure(monkeypatch)
    for lg in (access, main):
        (h,) = lg.handlers
        assert type(h) is logging.StreamHandler
        assert lg.propagate is False


def test_uvicorn_log_config_writes_access_lines_off_loop(uvicorn_loggers, monkeypatch):
    monkeypatch.delenv("ZIYA_LOG_SYNC", raising=False)
    access, main = _configure(monkeypatch, log_config=lu.uvicorn_log_config())
    for lg in (access, main):
        (h,) = lg.handlers
        assert isinstance(h, lu.OffLoopStreamHandler)
    # uvicorn's formatter and level are kept.
    assert type(access.handlers[0].formatter).__name__ == "AccessFormatter"
    assert access.level == logging.INFO
    # A stalled stdout no longer blocks the access log call.
    stream = BlockingStream()
    access.handlers[0].stream = stream
    try:
        # The call uvicorn's http protocol makes (httptools_impl.send).
        assert _call_with_deadline(lambda: access.info(
            '%s - "%s %s HTTP/%s" %d', "127.0.0.1:1", "GET", "/api/chat", "1.1", 200)), \
            "access_logger.info blocked on the stream write"
        assert stream.entered.wait(2)
        assert stream.lines == []
    finally:
        stream.release()
    assert lu.drain_logs(5)
    assert len(stream.lines) == 1 and 'GET /api/chat' in stream.lines[0]


def test_uvicorn_log_config_honours_sync_opt_out(uvicorn_loggers, monkeypatch):
    monkeypatch.setenv("ZIYA_LOG_SYNC", "1")
    access, _ = _configure(monkeypatch, log_config=lu.uvicorn_log_config())
    assert type(access.handlers[0]) is logging.StreamHandler


def test_server_passes_the_config_to_uvicorn():
    """The seam: start_server must hand the config to uvicorn.Config, or the
    default dictConfig reinstalls the blocking handlers."""
    import inspect
    from app import main
    src = inspect.getsource(main.start_server)
    at = src.index("uvicorn.Config(")
    assert "log_config=uvicorn_log_config()" in src[at:at + 200]
