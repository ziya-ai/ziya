import base64

import pytest

from app.utils.image_result_compaction import (
    sanitize_unsupported_images,
    unsupported_image_to_text_blocks,
)


def _img(mt, raw=b"<svg/>"):
    return {"type": "image", "source": {
        "type": "base64", "media_type": mt,
        "data": base64.b64encode(raw).decode()}}


def test_svg_becomes_text_png_survives():
    out = unsupported_image_to_text_blocks([_img("image/svg+xml"), _img("image/png")])
    assert out[0]["type"] == "text" and "<svg/>" in out[0]["text"]
    assert out[1]["type"] == "image"


def test_sanitize_heals_tool_result_in_conversation():
    conv = [{"role": "user", "content": [
        {"type": "tool_result", "tool_use_id": "t1",
         "content": [_img("image/svg+xml"), {"type": "text", "text": "x"}]}]}]
    assert sanitize_unsupported_images(conv) == 1
    kinds = [b["type"] for b in conv[0]["content"][0]["content"]]
    assert "image" not in kinds
    assert sanitize_unsupported_images(conv) == 0


# External MCP servers return images in MCP wire shape (data + mimeType, no
# "source").  Sent as-is, Bedrock rejects the whole request with
# "tool_result.content.N.image.source: Field required".
PNG = base64.b64encode(b"\x89PNG\r\n\x1a\n" + b"\0" * 32).decode()


def _mcp_result(mime="image/png"):
    block = {"type": "image", "data": PNG}
    if mime is not None:
        block["mimeType"] = mime
    return {"content": [{"type": "text", "text": "Loaded image/png"}, block]}


def test_mcp_wire_shape_image_gets_a_source_through_process_result():
    from app.tool_execution import _process_result
    out = _process_result(_mcp_result(), "mcp_download_file", "download_file")
    assert out[0] == {"type": "text", "text": "Loaded image/png"}
    assert out[1] == {"type": "image", "source": {
        "type": "base64", "media_type": "image/png", "data": PNG}}


def test_mcp_wire_shape_without_mime_defaults_to_png_and_svg_becomes_text():
    from app.tool_execution import _process_result
    out = _process_result(_mcp_result(mime=None), "mcp_x", "x")
    assert out[1]["source"]["media_type"] == "image/png"
    out = _process_result(_mcp_result(mime="image/svg+xml"), "mcp_x", "x")
    assert [b["type"] for b in out] == ["text", "text"]


def test_sanitize_heals_a_source_less_image_already_in_the_conversation():
    conv = [{"role": "user", "content": [
        {"type": "tool_result", "tool_use_id": "t1",
         "content": _mcp_result()["content"]}]}]
    assert sanitize_unsupported_images(conv) == 1
    img = conv[0]["content"][0]["content"][1]
    assert img["type"] == "image" and img["source"]["data"] == PNG
    assert sanitize_unsupported_images(conv) == 0


# ── every block list is normalized before it is sent ────────────────────
#
# A tool_result's block list goes to the provider as it is, and one block
# the Messages API does not accept fails the whole request.  The sweep over
# earlier messages runs before a fresh result is appended, so the list is
# normalized where it is built (_process_result) and again where it is
# appended (the tool loop), whichever tool or code path produced it.

def _api_valid(blocks):
    """Exactly the two shapes a tool_result block list may hold here."""
    from app.utils.image_result_compaction import SUPPORTED_IMAGE_MEDIA_TYPES
    for b in blocks:
        if b.get("type") == "text":
            assert set(b) == {"type", "text"} and isinstance(b["text"], str), b
        else:
            assert set(b) == {"type", "source"} and b["type"] == "image", b
            src = b["source"]
            assert set(src) == {"type", "media_type", "data"}, src
            assert src["type"] == "base64" and src["data"]
            assert src["media_type"] in SUPPORTED_IMAGE_MEDIA_TYPES
    return True


def _mixed_blocks():
    return [
        {"type": "text", "text": "Loaded", "annotations": {"audience": ["user"]},
         "_meta": {"x": 1}},
        {"type": "image", "data": PNG, "mimeType": "IMAGE/PNG"},
        {"type": "resource", "resource": {
            "uri": "slack://file/F1", "mimeType": "text/plain", "text": "resource body"}},
        {"type": "image", "data": "", "mimeType": "image/png"},
        {"type": "audio", "data": "AAAA", "mimeType": "audio/wav"},
        "a bare string",
    ]


def test_normalize_leaves_only_blocks_the_api_accepts():
    from app.utils.image_result_compaction import normalize_tool_result_blocks
    out = normalize_tool_result_blocks(_mixed_blocks())
    assert _api_valid(out)
    assert [b["type"] for b in out] == ["text", "image", "text", "text", "text", "text"]
    assert out[0] == {"type": "text", "text": "Loaded"}
    assert out[1]["source"] == {"type": "base64", "media_type": "image/png", "data": PNG}
    assert "slack://file/F1" in out[2]["text"] and "resource body" in out[2]["text"]
    assert "no image data" in out[3]["text"]
    assert "'audio'" in out[4]["text"] and "AAAA" not in out[4]["text"]
    assert out[5] == {"type": "text", "text": "a bare string"}
    assert normalize_tool_result_blocks(out) == out


def test_normalize_keeps_cache_control_and_other_api_block_types():
    from app.utils.image_result_compaction import normalize_tool_result_blocks
    doc = {"type": "document", "source": {"type": "text", "media_type": "text/plain", "data": "x"}}
    out = normalize_tool_result_blocks([
        {"type": "text", "text": "t", "cache_control": {"type": "ephemeral"}, "extra": 1},
        doc,
    ])
    assert out[0] == {"type": "text", "text": "t", "cache_control": {"type": "ephemeral"}}
    assert out[1] is doc


def test_resource_text_is_cleaned_and_bounded():
    from app.utils.image_result_compaction import (
        _RESOURCE_INLINE_LIMIT, normalize_tool_result_blocks,
    )
    hidden = "\U000e0041"  # Unicode tag character: invisible, used for smuggling
    [short] = normalize_tool_result_blocks([{"type": "resource", "resource": {
        "uri": "u", "text": f"vis{hidden}ible"}}])
    assert "visible" in short["text"] and hidden not in short["text"]
    body = "z" * (_RESOURCE_INLINE_LIMIT + 500)
    [long] = normalize_tool_result_blocks([{"type": "resource", "resource": {
        "uri": "u", "text": body}}])
    assert long["text"].count("z") == _RESOURCE_INLINE_LIMIT
    assert f"{len(body)} characters in total" in long["text"]
    [blob] = normalize_tool_result_blocks([{"type": "resource", "resource": {
        "uri": "u", "mimeType": "application/pdf", "blob": "QUJD"}}])
    assert "omitted" in blob["text"] and "QUJD" not in blob["text"]


def test_process_result_returns_only_blocks_the_api_accepts():
    from app.tool_execution import _process_result
    out = _process_result({"content": _mixed_blocks()[:5]}, "mcp_x", "x")
    assert _api_valid(out)
    assert [b["type"] for b in out] == ["text", "image", "text", "text", "text"]


@pytest.mark.asyncio
async def test_a_list_result_from_any_producer_is_normalized_before_it_is_sent(monkeypatch):
    """Seam: the tool loop itself, with a result that never went through
    _process_result.  The provider's second call must hold only blocks the
    API accepts."""
    import copy
    from unittest.mock import MagicMock, patch
    from app.providers.base import (
        StreamEnd, TextDelta, ToolUseEnd, ToolUseInput, ToolUseStart)
    from tests.test_repeat_block_recovery import _collect, _make_executor

    class _Provider:
        provider_name = "mock"

        def __init__(self):
            self.calls = []

        def supports_feature(self, name):
            return name == "image_tool_results"

        async def stream_response(self, conversation, system_content, tools, config):
            self.calls.append(copy.deepcopy(conversation))
            if len(self.calls) == 1:
                args = {"command": "true"}
                yield ToolUseStart(id="tu_1", name="mcp_run_shell_command", index=0)
                yield ToolUseInput(partial_json='{"command": "true"}', index=0)
                yield ToolUseEnd(id="tu_1", name="mcp_run_shell_command", input=args, index=0)
                yield StreamEnd(stop_reason="tool_use")
            else:
                yield TextDelta(content="Done.")
                yield StreamEnd(stop_reason="end_turn")

    async def _raw_list_result(ctx):
        yield {"type": "_tool_result", "tool_id": ctx.tool_id,
               "tool_name": ctx.tool_name, "result": _mixed_blocks()[:5]}

    ex = _make_executor()
    prov = _Provider()
    prov.build_assistant_message = ex.provider.build_assistant_message
    prov.build_tool_result_message = ex.provider.build_tool_result_message
    ex.provider = prov
    mgr = MagicMock()
    mgr.is_initialized = True
    monkeypatch.setenv("ZIYA_MAX_TOOL_ITERATIONS", "6")
    with patch("app.mcp.manager.get_mcp_manager", return_value=mgr), \
         patch("app.tool_execution.execute_single_tool", _raw_list_result), \
         patch("app.tool_batch.execute_single_tool", _raw_list_result):
        await _collect(ex.stream_with_tools(
            messages=[{"role": "user", "content": "get the file"}],
            tools=[], conversation_id="conv-list-result"))

    assert len(prov.calls) == 2  # the tool ran and the loop went on
    results = [b for m in prov.calls[1] if isinstance(m.get("content"), list)
               for b in m["content"]
               if isinstance(b, dict) and b.get("type") == "tool_result"]
    assert [r["tool_use_id"] for r in results] == ["tu_1"]
    sent = results[0]["content"]
    assert _api_valid(sent)
    assert [b["type"] for b in sent] == ["text", "image", "text", "text", "text"]
    assert sent[1]["source"]["data"] == PNG
