"""The mcp SDK's transport loggers do not print tracebacks for a dropped connection.

Seen 2026-12-24: chorus_mcp initialized, the next request failed opening a
TLS connection, and the console showed two 60-line httpx tracebacks ("Error
in post_writer", then Ziya's own) for a failure the connect retry recovered
from two seconds later.  The SDK logs from a background task with
logger.exception(); Ziya's client reports the same failure in one line.
"""
import logging

import pytest

from app.utils import mcp_sdk_compat as compat


class _Capture(logging.Handler):
    def __init__(self):
        super().__init__(level=logging.DEBUG)
        self.records = []

    def emit(self, record):
        self.records.append(record)


@pytest.fixture
def sdk_log():
    compat.quiet_transport_logging()
    logger = logging.getLogger("mcp.client.streamable_http")
    handler = _Capture()
    logger.addHandler(handler)
    old_level, old_propagate = logger.level, logger.propagate
    logger.setLevel(logging.DEBUG)
    logger.propagate = False
    yield logger, handler
    logger.removeHandler(handler)
    logger.setLevel(old_level)
    logger.propagate = old_propagate


def _log_exception(logger, message, exc):
    try:
        raise exc
    except type(exc):
        logger.exception(message)


def test_the_filter_is_installed_once_on_both_transport_loggers():
    compat.quiet_transport_logging()
    compat.quiet_transport_logging()
    for name in ("mcp.client.streamable_http", "mcp.client.sse"):
        filters = [f for f in logging.getLogger(name).filters if isinstance(f, compat._TransportLogFilter)]
        assert len(filters) == 1


def test_a_connection_failure_is_not_printed(sdk_log):
    import httpx
    logger, handler = sdk_log
    logger.warning("control")                       # the handler does receive this logger's records
    _log_exception(logger, "Error in post_writer", httpx.ConnectError(""))
    _log_exception(logger, "Error in post_writer", ConnectionResetError("reset"))
    assert [r.getMessage() for r in handler.records] == ["control"]


def test_session_termination_noise_is_not_printed(sdk_log):
    logger, handler = sdk_log
    logger.warning("Session termination failed: 202")
    logger.warning("Unknown SSE event: ping")
    assert [r.getMessage() for r in handler.records] == ["Unknown SSE event: ping"]


def test_any_other_exception_is_one_line_without_a_traceback(sdk_log):
    logger, handler = sdk_log
    _log_exception(logger, "Error parsing JSON response", ValueError("bad json at 3"))
    (record,) = handler.records
    assert record.getMessage() == "Error parsing JSON response: ValueError: bad json at 3"
    assert record.exc_info is None and record.exc_text is None
    assert record.levelno == logging.ERROR


def test_the_traceback_still_reaches_ziyas_logger_at_debug(sdk_log, monkeypatch):
    import httpx
    from unittest.mock import MagicMock
    import app.utils.logging_utils as lu
    fake = MagicMock()
    monkeypatch.setattr(lu, "logger", fake)
    logger, _handler = sdk_log
    _log_exception(logger, "Error in post_writer", httpx.ConnectError(""))
    (call,) = fake.debug.call_args_list
    assert "Error in post_writer" in call.args[0]
    assert isinstance(call.kwargs["exc_info"][1], httpx.ConnectError)
