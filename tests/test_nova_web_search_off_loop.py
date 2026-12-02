"""
nova_web_search must not make its Bedrock call on the event loop.

Stall-watchdog capture (2026-11-20, fourth dump): the loop made no callback
for over 4 s inside ``NovaWebSearchTool.execute -> GroundingService.query
-> client.converse``, a synchronous boto3 network call that takes as long
as the web search does.  Every other stream and request waited on it.
"""

import asyncio
import threading
from types import SimpleNamespace
from unittest.mock import patch

from app.mcp.tools.nova_grounding import NovaWebSearchTool


def _run(service_factory, **kwargs):
    seen = {}

    async def main():
        seen["loop_thread"] = threading.get_ident()
        return await NovaWebSearchTool().execute(**kwargs)

    with patch("app.services.grounding.get_grounding_service", service_factory):
        seen["result"] = asyncio.run(main())
    return seen


def test_query_runs_off_the_event_loop_thread():
    calls = []

    class _Service:
        def query(self, q, system_prompt=None):
            calls.append((threading.get_ident(), q, system_prompt))
            return SimpleNamespace(
                citations=[1], latency_ms=5, input_tokens=1, output_tokens=2,
                format_for_tool_result=lambda: "GROUNDED-ANSWER-3391")

    factory_threads = []

    def factory():
        factory_threads.append(threading.get_ident())
        return _Service()

    seen = _run(factory, query="  what is new  ", system_prompt="be brief",
                _workspace_path="/x")

    # Positive: the call happened with the stripped query and the prompt,
    # and its formatted result is what the tool returns.
    assert len(calls) == 1, calls
    ident, q, sp = calls[0]
    assert (q, sp) == ("what is new", "be brief")
    assert seen["result"] == {
        "content": [{"type": "text", "text": "GROUNDED-ANSWER-3391"}]}
    assert ident != seen["loop_thread"], (
        "GroundingService.query ran on the event loop thread")
    # Building the service creates a boto3 client on first use.
    assert factory_threads and factory_threads[0] != seen["loop_thread"], (
        "get_grounding_service ran on the event loop thread")


def test_failure_in_the_worker_is_still_reported_as_text():
    class _Service:
        def query(self, q, system_prompt=None):
            raise RuntimeError("boom-7712")

    seen = _run(lambda: _Service(), query="q")
    text = seen["result"]["content"][0]["text"]
    assert text == "Web search failed: boom-7712"


def test_empty_query_never_reaches_the_service():
    called = []
    seen = _run(lambda: called.append(1), query="   ")
    assert "must not be empty" in seen["result"]["content"][0]["text"]
    assert called == []
