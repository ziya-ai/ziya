"""Tests for Google-native / non-Bedrock fixes across provider, resolver, executor, and utils."""

import base64
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from app.providers.base import ProviderConfig, StreamEnd, ThinkingConfig, ToolUseStart, UsageEvent
from app.providers.google_direct import GoogleDirectProvider
from app.services.model_resolver import _call_anthropic, _call_google, call_service_model
from app.streaming_tool_executor import StreamingToolExecutor
from app.utils.image_result_compaction import (
    IMAGE_SEEN_PLACEHOLDER,
    compact_prior_image_results,
    image_result_counts,
)
from app.utils.token_calibrator import payload_text_chars


class _AsyncIter:
    def __init__(self, items):
        self._items = iter(items)

    def __aiter__(self):
        return self

    async def __anext__(self):
        try:
            return next(self._items)
        except StopIteration:
            raise StopAsyncIteration


def _make_provider(thinking_level=None, model_config=None):
    mock_client = MagicMock()
    mock_client.aio = MagicMock()
    mock_client.aio.models = MagicMock()
    from google import genai
    with patch.object(genai, "Client", return_value=mock_client):
        p = GoogleDirectProvider(
            model_id="gemini-3.8-flash",
            model_config=model_config or {"family": "gemini-3"},
            api_key="test-key",
            thinking_level=thinking_level,
        )
    p.client = mock_client
    return p


def _fc_chunk(name: str, args: dict, sig: bytes | None = None, finish_reason: str | None = "STOP"):
    fc = MagicMock()
    fc.name = name
    fc.args = args
    part = MagicMock()
    part.text = None
    part.thought = None
    part.function_call = fc
    part.thought_signature = sig
    cand = MagicMock()
    cand.finish_reason = finish_reason
    chunk = MagicMock()
    chunk.parts = [part]
    chunk.candidates = [cand]
    chunk.usage_metadata = None
    return chunk


def test_payload_text_chars_counts_google_native_parts():
    conversation = [
        {"role": "user", "content": "hello"},
        {
            "role": "model",
            "_google_native": True,
            "parts": [
                {"text": "calling tool"},
                {"_function_call": {"name": "file_read", "args": {"path": "README.md"}}},
            ],
        },
        {
            "role": "user",
            "_google_native": True,
            "parts": [
                {
                    "_function_response": {
                        "name": "file_read",
                        "response": {"content": "file contents here"},
                        # Image parts must NOT inflate text char count
                        "parts": [{"mime_type": "image/png", "data": "A" * 5000}],
                    }
                }
            ],
        },
    ]
    chars = payload_text_chars(conversation)
    # Must include "hello" (5) + "calling tool" (12) + args JSON + "file contents here" (18)
    # and must NOT include the 5000-byte base64 image payload.
    assert chars >= 5 + 12 + 18
    assert chars < 500


def test_google_native_image_tool_result_compaction_and_counts():
    conv = [
        {"role": "user", "content": "render diagram"},
        {
            "role": "user",
            "_google_native": True,
            "parts": [
                {
                    "_function_response": {
                        "name": "render_diagram",
                        "_tool_use_id": "google_tool_0",
                        "response": {"content": "Rendered PNG"},
                        "parts": [{"mime_type": "image/png", "data": "iVBORw0KGgo="}],
                    }
                }
            ],
        },
    ]
    assert image_result_counts(conv) == {1: 1}

    # Pinned tool_use_id stays intact
    assert compact_prior_image_results(conv, keep_recent=0, pinned_tool_use_ids=["google_tool_0"]) == 0
    assert image_result_counts(conv) == {1: 1}

    # Unpinned gets compacted and replaced with summary + placeholder
    compacted = compact_prior_image_results(conv, keep_recent=0)
    assert compacted == 1
    assert image_result_counts(conv) == {}
    fr = conv[1]["parts"][0]["_function_response"]
    assert "parts" not in fr
    assert "Rendered PNG" in fr["response"]["content"]
    assert IMAGE_SEEN_PLACEHOLDER in fr["response"]["content"]


def test_google_supports_feature():
    p = _make_provider(thinking_level=None, model_config={"family": "gemini-3"})
    assert p.supports_feature("image_tool_results") is True
    assert p.supports_feature("thinking") is False
    assert p.supports_feature("unknown_cap") is False

    p_think = _make_provider(thinking_level="medium")
    assert p_think.supports_feature("thinking") is True


@pytest.mark.asyncio
async def test_google_tool_ids_monotonic_across_iterations():
    p = _make_provider()

    p.client.aio.models.generate_content_stream = AsyncMock(
        return_value=_AsyncIter([_fc_chunk("file_read", {"path": "a.py"}, sig=b"sig1")])
    )
    ev1 = [e async for e in p.stream_response([{"role": "user", "content": "go"}], None, [], ProviderConfig())]

    p.client.aio.models.generate_content_stream = AsyncMock(
        return_value=_AsyncIter([_fc_chunk("file_list", {"path": "."}, sig=b"sig2")])
    )
    ev2 = [e async for e in p.stream_response([{"role": "user", "content": "next"}], None, [], ProviderConfig())]

    id1 = next(e.id for e in ev1 if isinstance(e, ToolUseStart))
    id2 = next(e.id for e in ev2 if isinstance(e, ToolUseStart))
    assert id1 != id2
    assert p._tool_id_to_name[id1] == "file_read"
    assert p._tool_id_to_name[id2] == "file_list"
    assert p._tool_id_to_signature[id1] == b"sig1"
    assert p._tool_id_to_signature[id2] == b"sig2"
    # Tool-call turns should report stop_reason="tool_use"
    end1 = next(e for e in ev1 if isinstance(e, StreamEnd))
    assert end1.stop_reason == "tool_use"


@pytest.mark.asyncio
async def test_google_finish_reason_and_thoughts_token_count():
    p = _make_provider()

    part = MagicMock()
    part.text = "partial output"
    part.thought = None
    part.function_call = None
    part.thought_signature = None

    cand = MagicMock()
    cand.finish_reason = "MAX_TOKENS"

    usage = MagicMock()
    usage.prompt_token_count = 1000
    usage.cached_content_token_count = 400
    usage.candidates_token_count = 200
    usage.thoughts_token_count = 150

    chunk = MagicMock()
    chunk.parts = [part]
    chunk.candidates = [cand]
    chunk.usage_metadata = usage

    p.client.aio.models.generate_content_stream = AsyncMock(return_value=_AsyncIter([chunk]))
    events = [e async for e in p.stream_response([{"role": "user", "content": "hi"}], None, [], ProviderConfig())]

    u = next(e for e in events if isinstance(e, UsageEvent))
    assert u.input_tokens == 600
    assert u.cache_read_tokens == 400
    assert u.thinking_tokens == 150
    assert u.output_tokens == 350

    end = next(e for e in events if isinstance(e, StreamEnd))
    assert end.stop_reason == "max_tokens"

    # Safety / refusal mapping
    assert GoogleDirectProvider._map_finish_reason("SAFETY", False) == "refusal"
    assert GoogleDirectProvider._map_finish_reason("RECITATION", False) == "refusal"
    assert GoogleDirectProvider._map_finish_reason("STOP", False) == "end_turn"


def test_google_tool_choice_none_and_multimodal_tool_result():
    p = _make_provider()
    tools = [{"name": "foo", "description": "bar", "input_schema": {"type": "object", "properties": {}}}]

    _, cfg_none = p._build_request(
        [{"role": "user", "content": "hi"}], None, tools, ProviderConfig(tool_choice="none")
    )
    assert cfg_none.tool_config.function_calling_config.mode == p._types.FunctionCallingConfigMode.NONE

    _, cfg_auto = p._build_request(
        [{"role": "user", "content": "hi"}], None, tools, ProviderConfig(tool_choice=None)
    )
    assert cfg_auto.tool_config.function_calling_config.mode == p._types.FunctionCallingConfigMode.AUTO

    # Multimodal tool result round-trip into FunctionResponsePart(inline_data=...)
    png_b64 = base64.b64encode(b"\x89PNG\r\n\x1a\n").decode("ascii")
    p._tool_id_to_name["google_tool_0"] = "render_diagram"
    msg = p.build_tool_result_message([{
        "tool_use_id": "google_tool_0",
        "content": [
            {"type": "text", "text": "Rendered diagram"},
            {"type": "image", "source": {"type": "base64", "media_type": "image/png", "data": png_b64}},
        ],
    }])
    converted = p._convert_messages([msg])
    fr = converted[0]["parts"][0].function_response
    assert fr.name == "render_diagram"
    assert fr.response == {"content": "Rendered diagram"}
    assert len(fr.parts) == 1
    assert fr.parts[0].inline_data.mime_type == "image/png"
    assert fr.parts[0].inline_data.data == b"\x89PNG\r\n\x1a\n"


@pytest.mark.asyncio
async def test_call_google_uses_google_genai_sdk():
    fake_resp = MagicMock()
    fake_resp.text = "hello from genai"
    fake_client = MagicMock()
    fake_client.models.generate_content.return_value = fake_resp

    with patch("app.utils.provider_detection.resolve_credential", return_value="fake-key"), \
         patch("app.providers.google_direct._get_or_create_client", return_value=fake_client):
        result = await _call_google(
            {"endpoint": "google", "model_id": "gemini-3.8-flash"},
            "Be concise.",
            "Say hi",
            256,
            0.2,
        )

    assert result == "hello from genai"
    kwargs = fake_client.models.generate_content.call_args.kwargs
    assert kwargs["model"] == "gemini-3.8-flash"
    assert kwargs["contents"] == "Say hi"
    assert kwargs["config"].system_instruction == "Be concise."
    assert kwargs["config"].max_output_tokens == 256
    assert kwargs["config"].temperature == 0.2


def test_estimate_message_tokens_counts_google_native_parts():
    msg_call = {
        "role": "model",
        "_google_native": True,
        "parts": [
            {"text": "A" * 40},
            {"_function_call": {"name": "file_read", "args": {"path": "B" * 40}}},
        ],
    }
    msg_resp = {
        "role": "user",
        "_google_native": True,
        "parts": [
            {"_function_response": {"name": "file_read", "response": {"content": "C" * 80}}},
        ],
    }
    assert StreamingToolExecutor._estimate_message_tokens(msg_call, None, False, "gemini") >= 20
    assert StreamingToolExecutor._estimate_message_tokens(msg_resp, None, False, "gemini") == 20


def test_google_measure_baseline_tokens():
    p = _make_provider()
    fake_resp = MagicMock()
    fake_resp.total_tokens = 1234
    p.client.models.count_tokens.return_value = fake_resp

    tools = [{"name": "file_read", "description": "Read a file", "input_schema": {"type": "object", "properties": {}}}]
    tokens = p.measure_baseline_tokens("System prompt", tools)
    assert tokens == 1234
    kwargs = p.client.models.count_tokens.call_args.kwargs
    assert kwargs["model"] == "gemini-3.8-flash"
    assert kwargs["config"].system_instruction == "System prompt"
    assert len(kwargs["config"].tools) == 1

    # Backend errors must be swallowed and return None
    p.client.models.count_tokens.side_effect = RuntimeError("quota exceeded")
    assert p.measure_baseline_tokens("System prompt", tools) is None


def test_google_per_request_thinking_effort_and_executor_seam():
    p = _make_provider(thinking_level="low")

    # Explicit request effort overrides provider default
    _, cfg_high = p._build_request(
        [{"role": "user", "content": "hi"}],
        None,
        [],
        ProviderConfig(thinking=ThinkingConfig(enabled=True, mode="enabled", effort="high", display="summary")),
    )
    assert str(cfg_high.thinking_config.thinking_level).endswith("HIGH")
    assert cfg_high.thinking_config.include_thoughts is True

    # xhigh/max alias to HIGH; quiet disables include_thoughts
    _, cfg_max = p._build_request(
        [{"role": "user", "content": "hi"}],
        None,
        [],
        ProviderConfig(thinking=ThinkingConfig(enabled=True, mode="enabled", effort="max", display="quiet")),
    )
    assert str(cfg_max.thinking_config.thinking_level).endswith("HIGH")
    assert cfg_max.thinking_config.include_thoughts is False

    # Empty effort falls back to provider's configured thinking_level
    _, cfg_fallback = p._build_request(
        [{"role": "user", "content": "hi"}],
        None,
        [],
        ProviderConfig(thinking=ThinkingConfig(enabled=True, mode="enabled", effort="", display="summary")),
    )
    assert str(cfg_fallback.thinking_config.thinking_level).endswith("LOW")

    # Seam: StreamingToolExecutor._build_provider_config threads ZIYA_THINKING_EFFORT for Gemini
    ex = StreamingToolExecutor.__new__(StreamingToolExecutor)
    ex.model_config = {"family": "gemini-3", "thinking_level": "medium"}
    with patch.dict("os.environ", {"ZIYA_THINKING_EFFORT": "high", "ZIYA_THINKING_DISPLAY": "summary"}, clear=False):
        pcfg = ex._build_provider_config(0)
    assert pcfg.thinking is not None
    assert pcfg.thinking.effort == "high"


def test_google_endpoint_disables_assistant_prefill():
    from app.agents.models import ModelManager
    from app.config.models_config import ENDPOINT_DEFAULTS

    assert ENDPOINT_DEFAULTS["google"]["supports_assistant_prefill"] is False
    cfg = ModelManager.get_model_config("google", "gemini-3.8-flash")
    assert cfg.get("supports_assistant_prefill") is False


@pytest.mark.asyncio
async def test_call_anthropic_uses_native_sdk_and_respects_unsupported_params():
    text_block = MagicMock(type="text", text="hello from anthropic")
    fake_resp = MagicMock(content=[text_block])
    fake_client = MagicMock()
    fake_client.messages.create.return_value = fake_resp

    with patch("app.utils.provider_detection.resolve_credential", return_value="sk-ant-test"), \
         patch("anthropic.Anthropic", return_value=fake_client) as mock_ctor:
        res = await _call_anthropic(
            {"endpoint": "anthropic", "model_id": "claude-haiku-4-5-20251001"},
            "Be brief.",
            "Ping",
            128,
            0.2,
        )

    assert res == "hello from anthropic"
    mock_ctor.assert_called_once_with(api_key="sk-ant-test")
    create_kwargs = fake_client.messages.create.call_args.kwargs
    assert create_kwargs["model"] == "claude-haiku-4-5-20251001"
    assert create_kwargs["system"] == "Be brief."
    assert create_kwargs["temperature"] == 0.2

    # Models that reject temperature (e.g. claude-opus-4-8) must not receive it
    fake_client.messages.create.reset_mock()
    with patch("app.utils.provider_detection.resolve_credential", return_value="sk-ant-test"), \
         patch("anthropic.Anthropic", return_value=fake_client):
        await _call_anthropic(
            {"endpoint": "anthropic", "model_id": "claude-opus-4-8"},
            "Be brief.",
            "Ping",
            128,
            0.2,
        )
    assert "temperature" not in fake_client.messages.create.call_args.kwargs

    # call_service_model dispatches anthropic to _call_anthropic (not _call_openai_compatible)
    with patch("app.services.model_resolver.resolve_service_model", return_value={"endpoint": "anthropic", "model_id": "claude-haiku-4-5-20251001", "region": "us-east-1"}), \
         patch("app.services.model_resolver._call_anthropic", new=AsyncMock(return_value="native")) as mock_ant:
        out = await call_service_model("default", "sys", "usr")
    assert out == "native"
    mock_ant.assert_awaited_once()


def test_memory_embedding_status_reports_provider_name_dynamically():
    from app.api.memory import embedding_status

    class CustomEmbedProvider:
        pass

    fake_store = MagicMock()
    fake_store.list_memories.return_value = []
    fake_cache = MagicMock()
    fake_cache.count = 0
    fake_cache.missing_ids.return_value = []

    with patch("app.services.embedding_service.get_embedding_provider", return_value=CustomEmbedProvider()), \
         patch("app.storage.memory.get_memory_storage", return_value=fake_store), \
         patch("app.services.embedding_service.get_embedding_cache", return_value=fake_cache):
        status = embedding_status()

    assert status["enabled"] is True
    assert status["provider"] == "customembedprovider"

