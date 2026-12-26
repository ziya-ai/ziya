"""ainvoke of the direct model wrappers gives text to both kinds of caller.

DirectOpenAIModel and DirectGoogleModel returned ``{"content": text}``.
Three callers read ``response.content`` and otherwise ``str(response)``
(the /quit tangent summary of ``ziya chat``, the delegate summary, the
compaction summary), so on the openai, zai, meta, local and google endpoints
the summary they stored was the dict's repr: ``{'content': '...'}``.
"""
import asyncio
from unittest.mock import patch

from app.agents.wrappers.invoke_result import InvokeResult


def _openai_model(chunks):
    from app.agents.wrappers.openai_direct import DirectOpenAIModel
    with patch.dict("os.environ", {"OPENAI_API_KEY": "sk-test"}):
        model = DirectOpenAIModel(model_name="glm-4.6")

    async def astream(messages, **kw):
        for c in chunks:
            yield c
    model.astream = astream
    return model


def test_invoke_result_reads_both_ways():
    r = InvokeResult(content="hello")
    assert r.content == "hello" and r["content"] == "hello" and r.get("content") == "hello"
    assert r == {"content": "hello"}
    assert InvokeResult().content == ""


def test_openai_wrapper_ainvoke_has_content_attribute():
    model = _openai_model([{"type": "text", "content": "Two "}, {"type": "tool_start"},
                           {"type": "text", "content": "lines."}])
    result = asyncio.run(model.ainvoke([]))
    assert result.content == "Two lines."
    assert result == {"content": "Two lines."}           # dict readers unchanged


def test_google_wrapper_ainvoke_has_content_attribute():
    from app.agents.wrappers.google_direct import DirectGoogleModel
    model = DirectGoogleModel.__new__(DirectGoogleModel)

    async def astream(messages, **kw):
        yield {"type": "text", "content": "Hi."}
    model.astream = astream
    result = asyncio.run(model.ainvoke([]))
    assert result.content == "Hi." and result == {"content": "Hi."}


def test_tangent_summary_is_the_text_not_a_dict_repr(tmp_path, monkeypatch):
    monkeypatch.setenv("ZIYA_USER_CODEBASE_DIR", str(tmp_path))
    from app.cli import CLI
    cli = CLI(files=[])
    cli._model = _openai_model([{"type": "text", "content": " Chose option B. "}])
    summary = asyncio.run(cli._summarize_tangent([{"type": "human", "content": "A or B?"}]))
    assert summary == "Chose option B."
