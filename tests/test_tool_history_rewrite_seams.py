"""
Seam tests for the tool-history rewrite: the module is only useful if
(a) build_messages_for_streaming actually applies it to assistant history
and (b) the providers place the history cache breakpoint on the resulting
stable prefix, on the first call of a turn as well as inside a tool loop.  These assert on the outermost surfaces —
the message list the model receives, and the cache_control stamps the
provider emits — not on the helper functions.
"""

import re
import sys
from unittest.mock import MagicMock, patch

import pytest

F4 = "`" * 4
FENCE_RE = re.compile(r"(?m)^`{3,}tool:")


def _fence(tool, header, syntax, body):
    return f"{F4}tool:{tool}|{header}|{syntax}\n{body}\n{F4}"


def _text_of(content):
    if isinstance(content, str):
        return content
    return "".join(b.get("text", "") for b in content if isinstance(b, dict) and b.get("type") == "text")


# ---------------------------------------------------------------------------
# Server hook
# ---------------------------------------------------------------------------

class TestServerHook:

    def test_build_messages_rewrites_assistant_tool_blocks(self):
        from app.server import build_messages_for_streaming
        # A different body per message: an identical body recurring later is
        # elided as redundant (plan_elisions), which is not what this checks.
        bodies = ["\n".join(f"m{i}l{k}" for k in range(80)) for i in range(5)]
        hist = []
        for i in range(5):
            blk = _fence("mcp_file_read", "🔐 file read: x.py", "python", bodies[i])
            hist.append({"type": "human", "content": f"q{i}"})
            hist.append({"type": "ai", "content": f"a{i}\n\n{blk}\n\nend{i}"})
        msgs = build_messages_for_streaming("new question", hist, [], "conv-seam-1")
        assistant = [m for m in msgs if m.get("role") == "assistant"]
        assert len(assistant) == 5
        for m, body in zip(assistant, bodies):
            txt = _text_of(m["content"])
            assert not FENCE_RE.search(txt), "rendered tool fence reached the model"
            assert 'tool="mcp_file_read"' in txt
            assert body in txt, "body must be preserved in full"

    def test_user_messages_untouched_by_hook(self):
        from app.server import build_messages_for_streaming
        pasted = _fence("mcp_file_read", "read", "text", "user pasted this")
        hist = [{"type": "human", "content": "look: " + pasted},
                {"type": "ai", "content": "ok"}]
        msgs = build_messages_for_streaming("q", hist, [], "conv-seam-2")
        users = [m for m in msgs if m.get("role") == "user"]
        assert any(pasted in _text_of(m["content"]) for m in users)


# ---------------------------------------------------------------------------
# Provider history breakpoint
# ---------------------------------------------------------------------------

@pytest.fixture
def anthropic_provider():
    mock_anthropic = MagicMock()
    mock_anthropic.AsyncAnthropic.return_value = MagicMock()
    with patch.dict(sys.modules, {"anthropic": mock_anthropic}):
        from app.providers.anthropic_direct import AnthropicDirectProvider
        yield AnthropicDirectProvider(
            model_id="claude-sonnet-4-20250514",
            model_config={"family": "claude"},
            api_key="sk-test-key",
        )


@pytest.fixture
def bedrock_provider():
    with patch("app.providers.bedrock_client_cache.get_persistent_bedrock_client") as g:
        g.return_value = MagicMock()
        from app.providers.bedrock import BedrockProvider
        yield BedrockProvider(
            model_id="anthropic.claude-sonnet-4-20250514-v1:0",
            model_config={"family": "claude"},
            aws_profile="test",
            region="us-west-2",
        )


def _turns(n):
    out = []
    for i in range(n):
        out.append({"role": "user", "content": f"q{i+1}"})
        if i < n - 1:
            out.append({"role": "assistant", "content": f"a{i+1}"})
    return out


def _stamped(messages):
    out = []
    for i, m in enumerate(messages):
        c = m.get("content")
        if isinstance(c, list) and any(isinstance(b, dict) and "cache_control" in b for b in c):
            out.append(i)
    return out


PROVIDERS = ["anthropic_provider", "bedrock_provider"]
# (fixture, breakpoint distance from the end, turns below the length floor,
#  turns at or just above it).  _turns(n) is 2n-1 messages.
BOUNDARY = [("anthropic_provider", 2, 1, 2), ("bedrock_provider", 4, 3, 4)]


class TestProviderHistoryBreakpoint:
    """One conversation breakpoint, a fixed distance from the end, on every
    call.  (A second, sticky breakpoint every N turns was specified here on
    2026-09-16 and never built; f7a343cb shipped this design instead, see
    design/tool-result-aging.md "Prompt-cache effect".)"""

    @pytest.mark.parametrize("prov,from_end,_below,_at", BOUNDARY)
    @pytest.mark.parametrize("iteration", [0, 2])
    def test_one_stamp_at_the_boundary_on_the_first_call_and_in_a_tool_loop(
            self, prov, from_end, _below, _at, iteration, request):
        p = request.getfixturevalue(prov)
        msgs = _turns(6)
        out = p.prepare_cache_control(msgs, iteration=iteration)
        assert _stamped(out) == [len(msgs) - from_end]

    @pytest.mark.parametrize("prov,from_end,_below,_at", BOUNDARY)
    def test_boundary_follows_the_end_of_history_across_turns(
            self, prov, from_end, _below, _at, request):
        p = request.getfixturevalue(prov)
        picks = [_stamped(p.prepare_cache_control(_turns(n), iteration=0)) for n in (5, 6, 7, 8)]
        assert picks == [[2 * n - 1 - from_end] for n in (5, 6, 7, 8)]

    @pytest.mark.parametrize("prov,from_end,below,at", BOUNDARY)
    def test_too_few_messages_are_left_unchanged(self, prov, from_end, below, at, request):
        p = request.getfixturevalue(prov)
        msgs = _turns(below)
        assert p.prepare_cache_control(msgs, iteration=0) == msgs
        # Positive control: one turn more is stamped.
        assert _stamped(p.prepare_cache_control(_turns(at), iteration=0)) == [2 * at - 1 - from_end]

    @pytest.mark.parametrize("prov", PROVIDERS)
    def test_a_marker_already_in_history_is_replaced_not_added_to(self, prov, request):
        p = request.getfixturevalue(prov)
        msgs = _turns(8)
        msgs[2] = {"role": "user", "content": [
            {"type": "text", "text": "q2", "cache_control": {"type": "ephemeral"}}]}
        out = p.prepare_cache_control(msgs, iteration=2)
        assert len(_stamped(out)) == 1 and 2 not in _stamped(out)

    @pytest.mark.parametrize("prov", PROVIDERS)
    def test_kill_switch_disables_everything(self, prov, request, monkeypatch):
        monkeypatch.setenv("ZIYA_DISABLE_PROMPT_CACHE", "1")
        p = request.getfixturevalue(prov)
        msgs = _turns(9)
        assert p.prepare_cache_control(msgs, iteration=0) == msgs
        assert p.prepare_cache_control(msgs, iteration=3) == msgs

    @pytest.mark.parametrize("prov", PROVIDERS)
    def test_input_not_mutated(self, prov, request):
        p = request.getfixturevalue(prov)
        msgs = _turns(6)
        assert _stamped(p.prepare_cache_control(msgs, iteration=0))
        assert all(isinstance(m["content"], str) for m in msgs)
