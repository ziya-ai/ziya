"""The handoff drafting turn (``/api/chat`` with ``background: true``,
app/utils/background_turn.py) must be able to CALL ``handoff_write`` and the
call must END.  Three server-side ways it could not, each pinned here:

1. ContextVars set inside ``stream_chunks`` do not reach the tool.  The
   background response is ``_keepalive_wrapper(background_turn.stream(
   stream_chunks(...)))`` and the wrapper drives every ``__anext__`` in a
   NEW task (``asyncio.ensure_future(_next())``), so ``set_conversation_id``
   at the top of ``stream_chunks`` lands in the first frame's task context
   and every later frame runs in a fresh copy of the wrapper's context.
   ``handoff_write`` resolves the record from ``get_conversation_id_or_none``
   (app/mcp/tools/context_management._resolve_chat_for_request) and gets
   None.  The relay path is immune: ``chat_turn_relay._pump`` drives the
   whole generator in one task.

2. The per-turn tool-call ceiling (MCPManager._exceeds_turn_ceiling) is
   keyed by conversation id, reset only at the start of an ORDINARY turn
   (``not self._background_turn``), and incremented by every builtin call
   (app/tool_execution.py) with the real conversation id.  A draft turn on a
   conversation whose own turn is at the ceiling is refused its first
   ``handoff_write``; and a draft's calls spend the live turn's budget.

3. The consent gate parks an ``ask``-mode call for 24 h (DEFAULT_TTL_MS)
   waiting for a human.  The drawer's stream reader ignores
   ``consent_opened`` frames and no ConsentPanel is mounted for a background
   turn (StreamedContent mounts one only inside ``hasStreamedContent``), so
   the turn hangs behind SSE keepalives.  Headless task runs solve this with
   ``unattended_denied_tools``; a background turn is not ``unattended``.
"""
import asyncio
import contextvars
import os
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from pydantic import BaseModel

os.environ.setdefault("ZIYA_TESTING", "1")

import app.server as server  # noqa: E402
from app import context as appctx  # noqa: E402
from app.mcp.enhanced_tools import DirectMCPTool  # noqa: E402
from app.mcp.manager import MCPManager  # noqa: E402
from app.mcp.tools.base import BaseMCPTool  # noqa: E402
from app.providers.base import StreamEnd, TextDelta, ToolUseEnd, ToolUseInput, ToolUseStart  # noqa: E402
from app.utils import background_turn as bt  # noqa: E402
from app.utils import consent_gate as cg  # noqa: E402
from tests.test_await_diff_apply import _Provider, _make_executor  # noqa: E402
from tests.test_chat_turn_endpoints import parse_frames  # noqa: E402

CONV = "conv-bg-tools"
BG_KEY = bt.feedback_key(CONV)
FINAL = [TextDelta(content="Draft saved."), StreamEnd(stop_reason="end_turn")]


# ── 1. ContextVars across the keepalive wrapper ───────────────────────────

@pytest.mark.asyncio
async def test_a_contextvar_set_in_the_first_frame_is_visible_in_later_frames():
    """Pure demonstration on the real wrapper: what stream_chunks sets
    before its first yield must still be set when a later frame runs."""
    seen = []

    async def gen():
        appctx.set_conversation_id(CONV)
        appctx.set_project_root("/tmp")
        yield "data: first\n\n"
        await asyncio.sleep(0)
        seen.append((appctx.get_conversation_id_or_none(), appctx.get_project_root_or_none()))
        yield "data: second\n\n"

    frames = [f async for f in server._keepalive_wrapper(gen())]
    assert frames == ["data: first\n\n", "data: second\n\n"]
    assert seen == [(CONV, "/tmp")], "the second frame ran in a context without the first frame's vars"


@pytest.mark.asyncio
async def test_a_background_turns_handoff_write_reaches_the_record(tmp_path, monkeypatch):
    """Seam: the body stream the chat endpoint builds for a background
    request (keepalive wrapper -> background_turn.stream -> stream_chunks),
    with stream_chunks replaced by a generator that does what the real one
    does: set the ContextVars, yield its heartbeat, then, frames later, run
    the REAL handoff_write tool, which resolves the record from them."""
    from app.mcp.tools.handoff_tools import HandoffWriteTool
    monkeypatch.setenv("ZIYA_HOME", str(tmp_path / "home"))
    (tmp_path / "proj").mkdir()
    results = []

    async def fake_stream_chunks(body):
        appctx.set_conversation_id(body["conversation_id"])
        appctx.set_project_root(str(tmp_path / "proj"))
        yield "data: {\"heartbeat\": true}\n\n"
        await asyncio.sleep(0)
        yield "data: {\"tool_start\": {}}\n\n"
        results.append(await HandoffWriteTool().execute(document="## State\nx", mode="replace"))
        yield "data: {\"content\": \"ok\"}\n\n"
        yield "data: {\"done\": true}\n\n"

    body = server._keepalive_wrapper(bt.stream(fake_stream_chunks({"conversation_id": CONV}), CONV))
    out = [f async for f in body]
    assert any("done" in f for f in out)
    assert len(results) == 1
    assert results[0].get("ok") is True, results[0]
    # Positive control: the relay drives the same generator in one task,
    # and there the tool does see the id.
    results.clear()
    async for _f in fake_stream_chunks({"conversation_id": CONV}):
        pass
    assert results[0].get("ok") is True


# ── a real builtin for the loop tests ─────────────────────────────────────

class _Args(BaseModel):
    document: str = "## State\nx"


class _FakeHandoffWrite(BaseMCPTool):
    name: str = "handoff_write"
    description: str = "fake"
    InputSchema = _Args
    calls: list = []

    async def execute(self, **kwargs):
        self.calls.append(dict(kwargs))
        return {"ok": True, "action": "created"}


def _write_call(tid):
    args = {"document": "## State\nx"}
    import json
    return [ToolUseStart(id=tid, name="handoff_write", index=0),
            ToolUseInput(partial_json=json.dumps(args), index=0),
            ToolUseEnd(id=tid, name="handoff_write", input=args, index=0),
            StreamEnd(stop_reason="tool_use")]


def _manager():
    """A real MCPManager for its guards, with nothing started."""
    mgr = MCPManager.__new__(MCPManager)
    mgr._turn_tool_counts = {}
    mgr._recent_tool_calls = {}
    mgr._loop_detection_window = 60
    mgr._max_recent_calls = 10
    mgr.is_initialized = True
    mgr.clients = {}
    return mgr


async def _run(script, mgr, tool, **kw):
    provider = _Provider(script)
    ex = _make_executor(provider)
    wrapped = DirectMCPTool(tool)
    ex._load_and_prepare_tools = AsyncMock(return_value=(
        [wrapped], [{"name": "handoff_write"}], {"handoff_write"}, set(), set()))
    events = []
    with patch("app.mcp.manager.get_mcp_manager", return_value=mgr), \
         patch("app.streaming_tool_executor.StreamingToolExecutor._FEEDBACK_GRACE_SECONDS", 0, create=True):
        async for ev in ex.stream_with_tools(messages=[{"role": "user", "content": "Go"}], tools=[],
                                             conversation_id=CONV, project_root="/tmp", **kw):
            events.append(ev)
            if len(events) > 400:
                break
    return provider, events


def _tool_results(events):
    return [e.get("result", "") for e in events if e.get("type") == "tool_display"]


# ── 2. the per-turn ceiling ───────────────────────────────────────────────

@pytest.mark.asyncio
async def test_a_draft_turn_is_not_refused_by_the_live_turns_ceiling(monkeypatch):
    monkeypatch.setenv("ZIYA_MAX_TOOLS_PER_TURN", "5")
    mgr = _manager()
    tool = _FakeHandoffWrite()
    tool.calls = []
    # The conversation's own turn has used its whole budget.
    mgr._turn_tool_counts[CONV] = 5

    _p, events = await _run([_write_call("t1"), FINAL], mgr, tool,
                            feedback_key=BG_KEY, hold_for_diff_apply=False)
    results = _tool_results(events)
    assert results, "harness: the loop did not run the tool at all"
    assert not any("ceiling" in r for r in results), results
    assert len(tool.calls) == 1
    # The live turn's budget is not spent by the draft.
    assert mgr._turn_tool_counts[CONV] == 5


@pytest.mark.asyncio
async def test_positive_control_an_ordinary_turn_resets_and_counts(monkeypatch):
    monkeypatch.setenv("ZIYA_MAX_TOOLS_PER_TURN", "5")
    mgr = _manager()
    tool = _FakeHandoffWrite()
    tool.calls = []
    mgr._turn_tool_counts[CONV] = 5
    _p, events = await _run([_write_call("t1"), FINAL], mgr, tool)
    assert len(tool.calls) == 1 and mgr._turn_tool_counts[CONV] == 1
    # And the ceiling itself still bites inside one turn.
    mgr2 = _manager()
    tool2 = _FakeHandoffWrite()
    tool2.calls = []
    mgr2._turn_tool_counts[CONV] = 5
    _p, events = await _run([_write_call("t1"), FINAL], mgr2, tool2,
                            feedback_key="block-key", hold_for_diff_apply=False)
    # A task block's key is not the background key: it is the conversation's
    # own turn and is counted as before.
    assert mgr2._turn_tool_counts[CONV] == 1


# ── 3. the consent gate ───────────────────────────────────────────────────

@pytest.fixture
def ask_mode(tmp_path, monkeypatch):
    cg.reset_for_tests(tmp_path / "consents")
    monkeypatch.setattr(cg, "_consent_config",
                        lambda: {"tools": {"handoff_write": {"default": cg.MODE_ASK}}})
    monkeypatch.setattr(cg, "DEFAULT_TTL_MS", 60_000)
    yield
    cg.reset_for_tests()


@pytest.mark.asyncio
async def test_a_background_turn_never_parks_on_a_consent_request(ask_mode):
    mgr = _manager()
    tool = _FakeHandoffWrite()
    tool.calls = []
    try:
        _p, events = await asyncio.wait_for(
            _run([_write_call("t1"), FINAL], mgr, tool, feedback_key=BG_KEY, hold_for_diff_apply=False),
            timeout=4)
    except asyncio.TimeoutError:
        pytest.fail("the background turn parked on a consent request nobody can answer")
    assert not [e for e in events if e.get("type") == "consent_opened"]
    assert tool.calls == []                        # refused, not run unattended
    # The model is told, in the tool result of its next request.
    assert len(_p.calls) == 2, "the turn did not go on to a second model call"
    sent = " ".join(_user_texts_of(_p.calls[1]))
    assert "refused" in sent.lower() and "no interactive conversation" in sent
    assert cg.ledger().open_for(CONV) == []


def _user_texts_of(conv):
    out = []
    for m in conv:
        if m.get("role") != "user":
            continue
        for b in (m.get("content") if isinstance(m.get("content"), list) else [{"text": m.get("content")}]):
            if not isinstance(b, dict):
                continue
            c = b.get("content", b.get("text"))
            out.append(c if isinstance(c, str) else " ".join(
                x.get("text", "") for x in c if isinstance(x, dict)) if isinstance(c, list) else str(c))
    return out


@pytest.mark.asyncio
async def test_positive_control_an_ordinary_turn_still_asks(ask_mode):
    mgr = _manager()
    tool = _FakeHandoffWrite()
    tool.calls = []
    opened = asyncio.Event()

    async def drive():
        return await _run([_write_call("t1"), FINAL], mgr, tool)

    task = asyncio.ensure_future(drive())
    for _ in range(200):
        await asyncio.sleep(0.02)
        if cg.ledger().open_for(CONV):
            opened.set()
            break
    assert opened.is_set(), "an ordinary turn did not open a consent request"
    rec = cg.ledger().open_for(CONV)[0]
    cg.ledger().record_answer(rec.request_id, "approve", scope=cg.SCOPE_ONCE, answered_by="test")
    _p, events = await asyncio.wait_for(task, 10)
    assert len(tool.calls) == 1
