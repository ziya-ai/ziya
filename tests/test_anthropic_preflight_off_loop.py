"""The Anthropic pre-flight token count runs off the event loop.

Stall reports of 2026-12-24: the loop thread was inside
``_estimate_request_tokens`` -> ``sync_client.messages.count_tokens``, a
synchronous HTTPS round trip (TLS handshake included), once per model call.
"""
import asyncio
import threading
from unittest.mock import MagicMock

from app.providers import anthropic_direct as ad
from app.providers.base import ErrorEvent, ErrorType, ProviderConfig


def _provider():
    p = ad.AnthropicDirectProvider.__new__(ad.AnthropicDirectProvider)
    p.model_id = "test-model"
    p.model_config = {}
    p._build_request = MagicMock(return_value={"model": "m", "messages": []})
    return p


async def _drain(agen):
    return [ev async for ev in agen]


def test_preflight_runs_off_the_loop_and_its_error_still_ends_the_stream():
    p = _provider()
    where = {}
    err = ErrorEvent(message="too big", error_type=ErrorType.CONTEXT_LIMIT,
                     retryable=False)

    def check(kwargs):
        where["check"] = threading.current_thread()
        where["kwargs"] = kwargs
        return err

    p._check_context_limit = check
    p._do_stream = MagicMock(side_effect=AssertionError("streamed past the pre-flight"))

    async def run():
        where["loop"] = threading.current_thread()
        return await _drain(p.stream_response([], None, [], ProviderConfig()))

    events = asyncio.run(run())
    assert where["kwargs"] == {"model": "m", "messages": []}   # control: it ran, on the built request
    assert where["check"] is not where["loop"]
    assert events == [err]                                     # the result still reaches the caller


def test_a_passing_preflight_goes_on_to_stream():
    p = _provider()
    p._check_context_limit = MagicMock(return_value=None)

    async def stream(_kwargs):
        yield "sentinel"

    p._do_stream = stream
    events = asyncio.run(_drain(p.stream_response([], None, [], ProviderConfig())))
    assert events == ["sentinel"]
    p._check_context_limit.assert_called_once()
