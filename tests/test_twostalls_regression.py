"""Regression seams for twostalls: cleanup, provider events and held runs."""
import asyncio
import threading
from unittest.mock import AsyncMock, patch

import pytest

from app.providers.base import ErrorEvent, ErrorType, StreamEnd
from app.utils.infra_errors import infra_kind, infra_kind_text, is_auth_failure
from app.utils import spawn_supervisor as sup
from tests.test_bedrock_stream_prompt_close import _Body, EVENTS, _provider, _config
from tests.test_stream_text_delta_wiring import _make_executor
from tests.test_task_infra_hold_integration import (
    _FaultExecutor, _launch, launch_client, project_dir, ziya_home,
)

STALE = ("InvalidSignatureException: Signature expired: 20261202T163355Z is now "
         "earlier than 20261202T163853Z (20261202T164353Z - 5 min.)")
STALL = "Stream stalled — no data for 204s"


@pytest.mark.parametrize("cancel_read", [False, True])
async def test_cleanup_keeps_loop_alive(cancel_read):
    loop = asyncio.get_running_loop()
    heartbeat = threading.Event()
    reading = threading.Event()
    release = threading.Event()
    close_threads = []
    responsive = []

    class Body(_Body):
        def __iter__(self):
            if cancel_read:
                reading.set()
                release.wait(3)
                return
            yield from super().__iter__()

        def close(self):
            close_threads.append(threading.get_ident())
            loop.call_soon_threadsafe(heartbeat.set)
            # Bounded so the old loop-blocking behavior fails, not hangs.
            responsive.append(heartbeat.wait(1))
            self.closed = True
            release.set()

    body = Body(EVENTS)
    stream = _provider()._parse_stream({"body": body}, _config())
    task = None
    try:
        if cancel_read:
            task = asyncio.create_task(anext(stream))
            async with asyncio.timeout(2):
                while not reading.is_set():
                    await asyncio.sleep(0.001)
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
        else:
            async for event in stream:
                if isinstance(event, StreamEnd):
                    break
            await stream.aclose()
        assert body.closed and close_threads
        assert all(responsive), "body.close blocked the event loop"
        assert threading.get_ident() not in close_threads
    finally:
        release.set()
        if task and not task.done():
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
        await stream.aclose()


@pytest.mark.parametrize("message", [STALL, STALE])
def test_saved_fault_is_an_outage(message):
    assert infra_kind_text(message) == "timeout"
    assert infra_kind(RuntimeError(message)) == "timeout"
    assert sup.classify({"status": "error", "error": message})[0] == "infra"


def test_stale_signature_is_not_expired_credentials():
    from app.providers.bedrock import BedrockProvider
    auth = type("Auth", (), {"is_auth_error": lambda self, text: True})()
    assert not is_auth_failure(RuntimeError(STALE), auth)
    assert BedrockProvider._classify_error(STALE) == ErrorType.READ_TIMEOUT
    assert BedrockProvider._classify_error(
        "InvalidSignatureException: signature does not match") == ErrorType.UNKNOWN
    assert infra_kind_text("InvalidSignatureException: signature does not match") == ""
    assert infra_kind_text("ExpiredTokenException: token expired") == "authentication_error"


@pytest.mark.parametrize("retryable", [False, True])
async def test_provider_timeout_survives_stream_executor(retryable):
    executor = _make_executor()
    calls = []
    # No timeout keyword: the classification must survive as a type.
    async def source(*args, **kwargs):
        calls.append(1)
        yield ErrorEvent(message="transport stopped", error_type=ErrorType.READ_TIMEOUT,
                         retryable=retryable)
    executor.provider.stream_response = source
    executor._credential_failure_behind_timeout = AsyncMock(return_value=None)
    executor._load_and_prepare_tools = AsyncMock(
        return_value=([], [], set(), set(), set()))
    classify = executor._classify_and_handle_error
    def no_wait(*args, **kwargs):
        result = classify(*args, **kwargs)
        result["delay"] = 0
        return result
    executor._classify_and_handle_error = no_wait
    with patch("app.plugins.get_active_auth_provider", return_value=None):
        chunks = [c async for c in executor.stream_with_tools(
            messages=[{"role": "user", "content": "Hi"}], tools=[])]
    assert calls
    if retryable:
        assert len(calls) > 1, "retryable provider type was discarded"
    else:
        assert len(calls) == 1, "non-retryable fault was replayed"
    errors = [c for c in chunks if c.get("error") == "connection_error"]
    assert errors, chunks
    assert "transport stopped" in str(errors)


@pytest.mark.parametrize("message", [STALL, STALE])
def test_fault_chunk_holds_real_task_run(message, launch_client):
    from app.utils.provider_error_chunks import build_provider_error_chunk
    chunk = build_provider_error_chunk(message, error_type=ErrorType.READ_TIMEOUT)
    class Executor(_FaultExecutor):
        async def stream_with_tools(self, *args, **kwargs):
            yield {"type": "text", "content": "partial work"}
            yield chunk
    tc, pid = launch_client
    run, card = _launch(tc, pid, Executor)
    assert run.status == "held", run.error
    assert run.held_reason == "connection_error"
    assert run.held_at_block_id == card["root"]["id"]
    assert message in run.error
