"""The Anthropic pre-flight asks count_tokens only when the request might not
fit, and never waits long for the answer.

Before 2026-12-24 every model call (each iteration of a tool loop) opened a
new HTTPS connection and uploaded the whole request to count_tokens first,
with the SDK's 600 s read timeout and two retries.
"""
from unittest.mock import MagicMock, patch

from app.providers import anthropic_direct as ad
from app.providers.base import ErrorEvent, ErrorType


def _provider(limit=200_000):
    p = ad.AnthropicDirectProvider.__new__(ad.AnthropicDirectProvider)
    p.model_id = "test-model"
    p.model_config = {"token_limit": limit}
    p.client = MagicMock(api_key="k")
    return p


def _request(chars):
    return {"model": "m", "max_tokens": 16_384,
            "messages": [{"role": "user", "content": "x" * chars}]}


def test_a_small_request_is_not_counted_over_the_network():
    p = _provider()
    p._estimate_request_tokens = MagicMock(side_effect=AssertionError("counted a small request"))
    assert p._check_context_limit(_request(50_000)) is None


def test_a_request_near_the_limit_is_counted_and_the_count_decides():
    p = _provider()
    big = _request(700_000)                       # ~200k by the heuristic
    p._estimate_request_tokens = MagicMock(return_value=100)
    assert p._check_context_limit(big) is None    # the accurate count overrules the estimate
    p._estimate_request_tokens.assert_called_once_with(big)

    p._estimate_request_tokens = MagicMock(return_value=190_000)
    err = p._check_context_limit(big)
    assert isinstance(err, ErrorEvent) and err.error_type == ErrorType.CONTEXT_LIMIT


def test_the_count_client_has_a_short_timeout_and_no_retries():
    p = _provider()
    with patch("anthropic.Anthropic") as ctor:
        ctor.return_value.messages.count_tokens.return_value = MagicMock(input_tokens=42)
        assert p._estimate_request_tokens(_request(10)) == 42
    kwargs = ctor.call_args.kwargs
    assert kwargs["api_key"] == "k"
    assert kwargs["timeout"] == ad._COUNT_TOKENS_TIMEOUT_S <= 15
    assert kwargs["max_retries"] == 0


def test_a_failed_count_falls_back_to_the_heuristic():
    p = _provider()
    req = _request(7_000)
    with patch("anthropic.Anthropic") as ctor:
        ctor.return_value.messages.count_tokens.side_effect = TimeoutError("slow")
        assert p._estimate_request_tokens(req) == p._heuristic_request_tokens(req) == 2_000


def test_the_heuristic_sees_tool_results_tool_inputs_and_images():
    p = _provider()
    base = p._heuristic_request_tokens({"messages": []})
    assert base == 0
    result = {"messages": [{"role": "user", "content": [
        {"type": "tool_result", "tool_use_id": "t", "content": [{"type": "text", "text": "y" * 3_500}]}]}]}
    assert p._heuristic_request_tokens(result) == 1_000
    call = {"messages": [{"role": "assistant", "content": [
        {"type": "tool_use", "id": "t", "name": "n", "input": {"a": "z" * 3_500}}]}]}
    assert p._heuristic_request_tokens(call) >= 1_000
    image = {"messages": [{"role": "user", "content": [{"type": "image", "source": {}}]}]}
    assert p._heuristic_request_tokens(image) == 1_600
