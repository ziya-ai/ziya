"""A Bedrock request is prepared off the event loop and without needless
copies (fourth stall report of 2026-12-06: the loop was in
_build_request_body's size census, with ~150 threads wanting the GIL).

Per model call the loop thread deep-copied the history, serialized every
body part for a log line, then serialized the body again to send it.
"""
import asyncio
import copy
import json
import threading

import pytest

from app.providers import bedrock as bm
from app.providers.base import ProviderConfig, ThinkingConfig


def _provider():
    p = bm.BedrockProvider.__new__(bm.BedrockProvider)
    p.model_config = {}
    p.model_id = "test-model"
    return p


def _history(n=8):
    out = []
    for i in range(n):
        role = "user" if i % 2 == 0 else "assistant"
        out.append({"role": role, "content": [
            {"type": "text", "text": f"m{i}", "cache_control": {"type": "ephemeral"}},
            {"type": "tool_use", "id": f"t{i}", "name": "n", "input": {"a": [1, 2]}}]})
    out[2]["content"] = "plain string message"
    return out


def test_cache_markers_move_without_copying_or_touching_the_history(monkeypatch):
    history = _history()
    before = copy.deepcopy(history)
    monkeypatch.setattr(bm.copy, "deepcopy",
                        lambda *_a, **_k: pytest.fail("deep-copied the history"))
    monkeypatch.delenv("ZIYA_DISABLE_PROMPT_CACHE", raising=False)
    out = _provider().prepare_cache_control(history, 0)
    assert history == before                         # the caller's array is unchanged
    marked = [(i, j) for i, m in enumerate(out) if isinstance(m["content"], list)
              for j, b in enumerate(m["content"]) if "cache_control" in b]
    assert marked == [(len(out) - 4, 1)]             # control: one marker, at the boundary
    # Unchanged parts are shared, not copied.
    assert out[0]["content"][1]["input"] is history[0]["content"][1]["input"]


def test_the_size_census_does_not_serialize_the_conversation(monkeypatch):
    seen, real = [], json.dumps
    monkeypatch.setattr(bm.json, "dumps", lambda v, *a, **k: (seen.append(v), real(v, *a, **k))[1])
    p = _provider()
    p._coalesce_same_role = lambda m: m
    p.prepare_cache_control = lambda m, i: m
    msgs = [{"role": "user", "content": "hi"}]
    body = p._build_request_body(msgs, "sys", [{"name": "t", "input_schema": {}}],
                                 ProviderConfig(max_output_tokens=10))
    assert any(v is body["tools"] for v in seen)     # control: the census ran
    assert not any(v is body["messages"] for v in seen)


class _Stop(Exception):
    pass


def test_the_request_is_built_and_serialized_off_the_event_loop(monkeypatch):
    where, real = {}, json.dumps

    def build(*_a, **_k):
        where["build"] = threading.current_thread()
        return {"messages": []}

    def dumps(v, *a, **k):
        if v == {"messages": []}:
            where["dumps"] = threading.current_thread()
            raise _Stop()
        return real(v, *a, **k)

    p = _provider()
    p._build_request_body = build
    monkeypatch.setattr(bm.json, "dumps", dumps)

    async def main():
        with pytest.raises(_Stop):
            async for _ in p.stream_response(
                    [], None, [], ProviderConfig(thinking=ThinkingConfig(enabled=False))):
                pass
        return threading.current_thread()

    loop_thread = asyncio.run(main())
    assert where["build"] is not loop_thread
    assert where["dumps"] is not loop_thread
    assert where["build"].name.startswith("ziya-turn")
