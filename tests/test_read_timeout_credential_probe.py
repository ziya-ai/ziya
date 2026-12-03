"""A Bedrock read timeout while the credential has expired must be reported
as a credential failure, not retried five times with five tracebacks.

Reported 2026-11-30: with an expired mwinit session the server log held
only ``Error in stream_with_tools iteration N: ... Read timed out`` plus a
full urllib3 stack, five times over, and nothing naming the cause.

Seams: the probe (``credential_preflight.credential_failure``, per endpoint;
the executor names no endpoint) -> the executor asks it once a failure is
classified ``read_timeout`` -> the turn
ends in ``authentication_error`` carrying the provider's help text (one
provider call, no retry); with a valid credential the retry proceeds as
before.  The loop tests run the real executor with a scripted provider
(harness in tests/test_await_diff_apply.py) and fail until the executor
diff is applied.
"""
import inspect
import logging
import os
import sys

import pytest

sys.path.insert(0, os.path.dirname(__file__))
import test_await_diff_apply as h  # noqa: E402

from app.providers.base import StreamEnd, TextDelta  # noqa: E402
from app.utils import credential_preflight as cp  # noqa: E402

TIMEOUT = ("AWSHTTPSConnectionPool(host='bedrock-runtime.us-west-2.amazonaws.com', "
           "port=443): Read timed out.")
HELP = "Your Midway session has expired.\nRun mwinit -o and try again."
OK = [TextDelta(content="Recovered."), StreamEnd(stop_reason="end_turn")]


class _Prov:
    def __init__(self, ok, msg):
        self.ok, self.msg, self.calls = ok, msg, 0

    def check_credentials(self, profile_name=None, region=None):
        self.calls += 1
        return self.ok, self.msg

    def get_credential_help_message(self, ctx=None):
        return HELP


@pytest.fixture(autouse=True)
def _clean(monkeypatch):
    cp.reset_for_tests()
    monkeypatch.delenv(cp.SKIP_ENV, raising=False)
    yield
    cp.reset_for_tests()


# ── the probe ─────────────────────────────────────────────────────────────

def test_an_expired_credential_yields_the_providers_help_text(monkeypatch):
    prov = _Prov(False, "failed to initialize iibs client: Request to IDP URL https://idp "
                        "did not redirect. Status code: 401.You may need to authenticate by running mwinit.")
    monkeypatch.setattr("app.plugins.get_active_auth_provider", lambda: prov)
    assert cp.credential_failure("bedrock") == HELP
    assert prov.calls == 1
    # The launch preflight's cache learns the verdict too.
    assert cp.check_endpoint("bedrock") == (False, HELP)
    assert prov.calls == 1


def test_a_valid_credential_and_a_network_failure_are_not_auth(monkeypatch):
    prov = _Prov(True, "Authenticated as arn:aws:sts::1:assumed-role/x")
    monkeypatch.setattr("app.plugins.get_active_auth_provider", lambda: prov)
    assert cp.credential_failure("bedrock") is None
    # The check itself could not reach the network: that is the outage the
    # timeout already reports, not an expired credential.
    prov = _Prov(False, "AWS credentials invalid: Could not connect to the endpoint URL: https://sts")
    monkeypatch.setattr("app.plugins.get_active_auth_provider", lambda: prov)
    assert cp.credential_failure("bedrock") is None
    assert prov.calls == 1                                   # control: it was asked


def test_the_probe_never_blocks_a_retry_it_cannot_judge(monkeypatch):
    monkeypatch.setattr("app.plugins.get_active_auth_provider", lambda: None)
    assert cp.credential_failure("bedrock") is None

    def _boom():
        raise RuntimeError("no plugins")
    monkeypatch.setattr("app.plugins.get_active_auth_provider", _boom)
    assert cp.credential_failure("bedrock") is None
    monkeypatch.setenv(cp.SKIP_ENV, "1")
    monkeypatch.setattr("app.plugins.get_active_auth_provider", lambda: _Prov(False, "expired"))
    assert cp.credential_failure("bedrock") is None


# ── through the streaming loop ────────────────────────────────────────────

class _Capture(logging.Handler):
    """The executor's logger is mode-aware and does not propagate, so caplog
    never sees it; a handler on the logger itself does."""
    def __init__(self):
        super().__init__(logging.DEBUG)
        self.records = []

    def emit(self, record):
        self.records.append(record)


@pytest.fixture
def records():
    from app.streaming_tool_executor import logger as exe_logger
    exe_logger.debug("Initialize logger before attaching the test handler")
    inner = getattr(exe_logger, "_logger", exe_logger)
    old = inner.level
    inner.setLevel(logging.DEBUG)
    h = _Capture()
    inner.addHandler(h)
    yield h.records
    inner.removeHandler(h)
    inner.setLevel(old)


def _raising_provider():
    class Raising(h._Provider):
        async def stream_response(self, conversation, system_content, tools, config):
            if not self.calls:
                self.calls.append(__import__("copy").deepcopy(conversation))
                raise RuntimeError(TIMEOUT)
            async for ev in super().stream_response(conversation, system_content, tools, config):
                yield ev
    return Raising


def _on_bedrock(monkeypatch):
    make = h._make_executor

    def wrapped(provider):
        ex = make(provider)
        ex.endpoint = "bedrock"
        return ex
    monkeypatch.setattr(h, "_make_executor", wrapped)
    monkeypatch.setattr(h, "_Provider", _raising_provider())


@pytest.mark.asyncio
async def test_a_timeout_with_an_expired_credential_ends_in_an_auth_error(monkeypatch, records):
    _on_bedrock(monkeypatch)
    probes = []
    monkeypatch.setattr(cp, "credential_failure", lambda ep: probes.append(ep) or HELP)
    provider, events = await h._run([[], OK], None)
    assert probes == ["bedrock"]
    assert len(provider.calls) == 1, "the timeout was retried instead of reported"
    error, = [e for e in events if e.get("type") == "error"]
    assert error["error_type"] == "authentication_error"
    assert error["content"] == HELP and TIMEOUT in error["detail"]
    # The log names the cause, once, without a stack for the retryable timeout.
    errors = [r for r in records if r.levelno >= logging.ERROR]
    assert any("AUTH_ERROR" in r.getMessage() and "Midway session has expired" in r.getMessage()
               for r in errors)
    assert not any(r.exc_info and "Read timed out" in str(r.exc_info[1]) for r in errors)
    assert not any("READ_TIMEOUT_RETRY" in r.getMessage() for r in records)


@pytest.mark.asyncio
async def test_a_timeout_with_a_valid_credential_is_retried_as_before(monkeypatch, records):
    _on_bedrock(monkeypatch)
    probes = []
    monkeypatch.setattr(cp, "credential_failure", lambda ep: probes.append(ep) and None)
    provider, events = await h._run([[], OK], None)
    assert probes == ["bedrock"]
    assert len(provider.calls) == 2
    assert not [e for e in events if e.get("type") == "error"]
    assert "".join(e.get("content", "") for e in events if e.get("type") == "text").endswith("Recovered.")
    assert any("READ_TIMEOUT_RETRY" in r.getMessage() for r in records)
    # The one line says what happened; the traceback is debug, not error.
    line = [r for r in records if "Error in stream_with_tools iteration" in r.getMessage()]
    assert line and all(r.levelno == logging.WARNING and not r.exc_info for r in line)
    assert any(r.levelno == logging.DEBUG and r.exc_info for r in records)
    assert not [r for r in records if r.levelno >= logging.ERROR]


@pytest.mark.asyncio
async def test_an_endpoint_without_a_check_is_retried_as_before(monkeypatch):
    # The executor names no endpoint; the preflight module answers None for
    # one it cannot check (here: unset) and the timeout is retried.
    monkeypatch.setattr(h, "_Provider", _raising_provider())
    provider, events = await h._run([[], OK], None)
    assert len(provider.calls) == 2 and not [e for e in events if e.get("type") == "error"]


def test_endpoints_without_a_credential_check_answer_none(monkeypatch):
    assert cp.credential_failure(None) is None
    assert cp.credential_failure("local") is None
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    assert "ANTHROPIC_API_KEY" in (cp.credential_failure("anthropic") or "")
    monkeypatch.setenv("ANTHROPIC_API_KEY", "k")
    assert cp.credential_failure("anthropic") is None


def test_the_probe_runs_after_classification_and_only_for_read_timeouts():
    from app.streaming_tool_executor import StreamingToolExecutor
    src = inspect.getsource(StreamingToolExecutor._stream_with_tools_impl)
    at = src.index("_credential_failure_behind_timeout(")
    handler = src.rindex("except Exception as e:  # Intentionally broad", 0, at)
    assert src.rindex("self._classify_and_handle_error(", 0, at) > handler
    assert "error_info['type'] == 'read_timeout'" in src[at - 200:at]
    # The traceback is not printed before the failure is classified.
    assert "exc_info=True" not in src[handler:at]
    # And a failure that is retried never gets it at ERROR.
    tail = src[at:at + 900]
    assert "exc_info=e" in tail and "error_info['type'] == 'generic'" in tail
