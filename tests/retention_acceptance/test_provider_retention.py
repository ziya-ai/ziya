"""Acceptance at the NEXT provider request, not the unused result-for-model event.

Only model/network are faked. Uses the repository MockLLMProvider and real
StreamingToolExecutor, builtin dispatch, signing, sanitizer, provider assembly.
"""
import copy
import hashlib
import json
import re
from unittest.mock import MagicMock, patch

import pytest
from pydantic import BaseModel
from ..test_e2e_pipeline import MockLLMProvider
from app.providers.base import StreamEnd, TextDelta, ToolUseStart, ToolUseEnd, ToolUseInput
from app.mcp.tools.base import BaseMCPTool

HANDLE = re.compile(r"tr-[0-9a-f]{32}")


def thread_text(size):
    # Spaces/punctuation prevent accidental base64 normalization. Deliberately
    # single-line JSON; line paging cannot solve this real Slack result shape.
    return json.dumps({"messages": [
        {"text": "HEAD " + "first clause. " * size},
        {"text": "MIDDLE " + "second clause. " * size},
        {"text": "TAIL " + "final clause. " * size},
    ], "hasMore": True, "nextCursor": "remote-page-two-opaque"})


async def run_provider(root, tools, name, args=None):
    class Observe(MockLLMProvider):
        def __init__(self):
            super().__init__([
                [ToolUseStart(id="acceptance-invoke", name=name, index=0),
                 ToolUseInput(partial_json=json.dumps(args or {}), index=0),
                 ToolUseEnd(id="acceptance-invoke", name=name, input=args or {}, index=0),
                 StreamEnd(stop_reason="tool_use")],
                [TextDelta(content="DONE without repeating the handle"), StreamEnd(stop_reason="end_turn")],
            ])
            self.requests = []
            self.schemas = []

        async def stream_response(self, messages, system_content, tools, config):
            self.requests.append(copy.deepcopy(messages))
            self.schemas.append(copy.deepcopy(tools))
            async for event in super().stream_response(messages, system_content, tools, config):
                yield event

    # Advertise the REAL registered reader when installed; never stub a
    # phantom reader merely to bypass the capture gate.
    from app.mcp.builtin_tools import get_builtin_tools_for_category
    tools = list(tools) + [cls() for cls in get_builtin_tools_for_category('chat_history')
                          if cls().name in ('result_read', 'tool_result_read')]
    provider = Observe()
    manager = MagicMock()
    manager.is_initialized = True
    manager._exceeds_turn_ceiling.return_value = False
    manager._is_repetitive_call.return_value = False
    from app.streaming_tool_executor import StreamingToolExecutor
    with patch.object(StreamingToolExecutor, "__init__", lambda self, **kw: self.__dict__.update(
        provider=provider, bedrock=None, model_id="mock-model",
        model_config={"family": "claude", "token_limit": 200000, "max_output_tokens": 4096,
                      "name": "mock", "supports_extended_context": False},
        temperature_override=None, max_tokens_override=None)), \
        patch("app.mcp.manager.get_mcp_manager", return_value=manager), \
        patch("app.mcp.enhanced_tools.create_secure_mcp_tools", return_value=[]):
        events = [e async for e in StreamingToolExecutor().stream_with_tools(
            [{"role": "user", "content": "Read the tool result"}], extra_tools=tools,
            conversation_id=__import__('app.context', fromlist=['get_conversation_id_or_none']).get_conversation_id_or_none(),
            project_root=str(root))]
    assert provider._call_count == 2, events
    if name == 'tool_result_read':
        assert 'tool_result_read' in json.dumps(provider.schemas[0]), 'Reader omitted from real provider tools'
    results = [block for msg in provider.requests[1] if isinstance(msg.get("content"), list)
               for block in msg["content"] if block.get("type") == "tool_result"]
    assert len(results) == 1, provider.requests[1]
    return results[0]["content"], events


async def run_text(root, source):
    class Input(BaseModel):
        pass

    calls = []

    class Probe(BaseMCPTool):
        name: str = "retention_probe"
        description: str = "Return a fetched text page"
        InputSchema = Input

        async def execute(self, **kwargs):
            calls.append(kwargs)
            return {"content": [{"type": "text", "text": source}]}

    out = await run_provider(root, [Probe()], "retention_probe")
    assert len(calls) == 1
    return out


def handle_in(text):
    match = HANDLE.search(text)
    assert match, "No retrievable handle in the actual next provider request"
    return match.group(0)


def reconstruct(handle, source):
    # Import only after capture assertion: current product fails at the loss
    # boundary, not merely because a proposed module does not exist yet.
    from app.utils.tool_result_store import read_page
    offset, chunks = 0, []
    while True:
        page = read_page(handle, offset=offset, max_chars=6000)
        assert page["offset"] == offset
        assert page["total_chars"] == len(source)
        assert page["sha256"] == hashlib.sha256(source.encode()).hexdigest()
        assert len(json.dumps(page, ensure_ascii=True)) <= 10000
        chunks.append(page["text"])
        assert not HANDLE.search(page["text"]), "Reader recursively retained its own page"
        if page["eof"]:
            break
        assert page["next_offset"] > offset
        offset = page["next_offset"]
    assert "".join(chunks) == source
    parsed = json.loads("".join(chunks))
    assert parsed["messages"][1]["text"].startswith("MIDDLE")
    assert parsed["messages"][-1]["text"].startswith("TAIL")
    assert parsed["nextCursor"] == "remote-page-two-opaque"


@pytest.mark.asyncio
@pytest.mark.parametrize("size", [500, 3000], ids=["medium-persistence-loss", "large-live-loss"])
async def test_next_request_and_all_pages(isolated, size):
    root, _ = isolated
    source = thread_text(size)
    actual, _ = await run_text(root, source)
    handle = handle_in(actual)
    from app.utils.tool_result_sanitizer import MAX_CONTEXT_RESULT_CHARS
    if len(source) < MAX_CONTEXT_RESULT_CHARS:
        assert source in actual, 'Retention must not shorten a medium live result'
    else:
        assert source[:MAX_CONTEXT_RESULT_CHARS - 1000] in actual, 'Live prefix must use the existing cap, allowing bounded receipt overhead'
    reconstruct(handle, source)


@pytest.mark.asyncio
async def test_small_result_unchanged(isolated):
    from app.mcp.tool_result_demarcation import wrap_tool_result_for_model
    root, _ = isolated
    source = '{"messages":[{"text":"short"}],"hasMore":false}'
    actual, _ = await run_text(root, source)
    assert actual == wrap_tool_result_for_model(source, "retention_probe")
    assert not HANDLE.search(actual)


@pytest.mark.asyncio
async def test_show_document_never_leaks_private_body(isolated):
    root, _ = isolated
    from app.mcp.tools.show_document import ShowDocumentTool
    private = "PRIVATE_USER_ONLY_SENTINEL " * 1000
    (root / "report.md").write_text(private)
    actual, events = await run_provider(root, [ShowDocumentTool()], "show_document", {"path": "report.md"})
    assert "PRIVATE_USER_ONLY_SENTINEL" not in actual
    assert not HANDLE.search(actual)
    displays = [e["result"] for e in events if e.get("type") == "tool_display"]
    assert any("PRIVATE_USER_ONLY_SENTINEL" in d for d in displays)
    from app.utils.server_turn import render_tool_block
    saved = render_tool_block({"tool_name": "show_document"},
                              {"tool_name": "show_document", "result": displays[0]}, "")
    assert not HANDLE.search(saved), "Persistence must not retain user-only display as model-readable text"


@pytest.mark.asyncio
async def test_encryption_failure_has_no_dead_handle_or_plaintext(isolated, monkeypatch):
    root, encryptor = isolated
    source = thread_text(3000)
    # A dangerous existing ALE fallback: enabled category, encrypt returns input.
    monkeypatch.setattr(encryptor, "encrypt", lambda plaintext, *a, **kw: plaintext)
    actual, _ = await run_text(root, source)
    assert not HANDLE.search(actual)
    assert "not retained" in actual.lower() or "retention unavailable" in actual.lower()
    from app.utils.tool_result_sanitizer import MAX_CONTEXT_RESULT_CHARS
    assert source[:MAX_CONTEXT_RESULT_CHARS - 1000] in actual, 'Failed retention must preserve live budget, allowing bounded warning overhead'
    home = root.parent / "home"
    for path in home.rglob("*"):
        if path.is_file():
            assert b"remote-page-two-opaque" not in path.read_bytes(), path
