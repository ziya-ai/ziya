"""app/utils/server_turn.py: a chat turn the server starts, runs and saves
with no browser (design/conversation-post.md slice 2).

Real records under a temp ZIYA_HOME and the real relay; only the model
stream is replaced (``stream_factory``).  Seams:

  * post (submit, idle target) -> server turn -> the answer is in the
    target's record, with NO subscriber at any point;
  * the body handed to the stream comes from the record: target project's
    root, folded history, the post as the question, diff-apply hold off;
  * a subscriber that comes and goes does not get the turn cancelled
    (control: an ordinary turn is);
  * stop / supersede / error are written as the message's turnStatus;
  * a tool block the assembler writes is one tool_history_rewrite parses;
  * the source turn's context does not leak into the started turn.
"""
import asyncio
import json
import time
from pathlib import Path

import pytest

import app.agents.chat_turn_relay as relay
from app.models.chat import ChatCreate
from app.storage.chats import ChatStorage
from app.utils import chat_post as cp
from app.utils import server_turn as st
from app.utils.paths import get_project_dir

A, B = "proj-a", "proj-b"
ROOT = Path(__file__).resolve().parents[1]


def sse(payload) -> str:
    return f"data: {json.dumps(payload)}\n\n"


def text(s):
    return sse({"content": s})


DONE = sse({"done": True})


def resolve(pin):
    return pin, {"X-Ziya-Model": "test-model"}


def _seed_project(home, pid):
    pdir = home / "projects" / pid
    (pdir / "chats").mkdir(parents=True)
    now = int(time.time() * 1000)
    (pdir / "project.json").write_text(json.dumps({
        "id": pid, "name": pid, "path": f"/work/{pid}",
        "settings": {"defaultContextIds": [], "defaultSkillIds": []},
        "createdAt": now, "lastAccessedAt": now}))
    return pdir


def _disk(pid, cid):
    return json.loads((get_project_dir(pid) / "chats" / f"{cid}.json").read_text())


def _write(pid, cid, raw):
    s = ChatStorage(get_project_dir(pid))
    s._write_json(s._chat_file(cid), raw)


@pytest.fixture
def env(tmp_path, monkeypatch):
    home = tmp_path / ".ziya"
    home.mkdir()
    monkeypatch.setenv("ZIYA_HOME", str(home))
    from app.storage import chat_index
    chat_index.invalidate()
    cp._reset_for_tests()
    relay._reset_for_tests()
    a_dir, b_dir = _seed_project(home, A), _seed_project(home, B)
    src = ChatStorage(a_dir).create(ChatCreate(title="Source"))
    dst = ChatStorage(b_dir).create(ChatCreate(title="Target"))
    raw = _disk(B, dst.id)
    raw["messages"] = [
        {"id": "h1", "role": "human", "content": "first q", "timestamp": 1},
        {"id": "a1", "role": "assistant", "content": "first a", "timestamp": 2},
        {"id": "hm", "role": "human", "content": "muted q", "timestamp": 3, "muted": True},
    ]
    _write(B, dst.id, raw)
    yield src.id, dst.id
    relay._reset_for_tests()
    cp._reset_for_tests()


def factory(frames, seen, gate=None, gate_after=None):
    def make(body):
        seen["body"] = body

        async def gen():
            from app.context import get_conversation_id_or_none
            seen["ctx_conversation"] = get_conversation_id_or_none()
            for i, f in enumerate(frames):
                if gate is not None and i == gate_after:
                    await gate.wait()
                yield f
                await asyncio.sleep(0)
        return gen()
    return make


async def wait_done(cid, timeout=3.0):
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        s = relay.status(cid)
        if s is not None and not s["active"]:
            return s
        await asyncio.sleep(0.005)
    raise AssertionError("turn did not finish")


async def wait_for(pred, timeout=3.0):
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        v = pred()
        if v:
            return v
        await asyncio.sleep(0.005)
    raise AssertionError("condition not reached")


async def submit(src, dst, frames, seen, **fkw):
    return await cp.post_to_chat(
        src, dst, "please look at X", "submit", active_turn_id=lambda c: None,
        start_turn=lambda cid, msg: st.start_server_turn(
            cid, {"kind": "peer_post", "messageId": msg["id"]},
            stream_factory=factory(frames, seen, **fkw), resolve_model=resolve))


def _answer(dst):
    return [m for m in _disk(B, dst)["messages"] if m.get("serverTurn")]


# ── the whole path ────────────────────────────────────────────────────────

async def test_submit_to_an_idle_target_runs_and_saves_with_no_subscriber(env):
    src, dst = env
    from app.context import get_conversation_id_or_none, set_conversation_id
    set_conversation_id(src)
    seen = {}
    out = await submit(src, dst, [text("Looked at X. "), text("It is fine."), DONE], seen)
    assert out["delivery"] == "turn_started" and out["turnId"]
    status = await wait_done(dst)
    assert status["server_authored"] is True and status["subscribers"] == 0
    assert status["turn_id"] == out["turnId"] and status["end_reason"] == "completed"

    msgs = _disk(B, dst)["messages"]
    assert [m["role"] for m in msgs] == ["human", "assistant", "human", "peer", "assistant"]
    ans = msgs[-1]
    assert ans["content"] == "Looked at X. It is fine."
    assert ans["turnStatus"] == "complete" and ans["_serverAuthored"] is True
    assert ans["serverTurn"] == {"turnId": out["turnId"], "kind": "peer_post",
                                 "messageId": out["messageId"]}
    assert _disk(B, dst)["hasUnreadResponse"] is True

    body = seen["body"]
    assert body["conversation_id"] == dst
    assert body["config"]["project_root"] == f"/work/{B}"          # the TARGET's project
    # On only when the executor ends the hold for an unwatched turn.
    assert body["config"]["hold_for_diff_apply"] is st.viewer_gated_hold()
    assert body["question"].startswith(cp.POST_PREFIX) and body["question"].endswith("please look at X")
    assert [(h["type"], h["content"]) for h in body["chat_history"]] == [
        ("human", "first q"), ("ai", "first a")]                    # muted message left out
    # The started turn does not run in the source turn's context.
    assert get_conversation_id_or_none() == src                     # control: it was set here
    assert seen["ctx_conversation"] is None
    assert cp.is_peer_driven(dst, lambda c: out["turnId"])


async def test_default_starter_is_the_server_turn_and_a_failure_is_reported(env, monkeypatch):
    src, dst = env
    calls = []

    async def fake(cid, trigger=None, **kw):
        calls.append((cid, trigger))
        return "turn-x"
    monkeypatch.setattr(st, "start_server_turn", fake)
    out = await cp.post_to_chat(src, dst, "one", "submit", active_turn_id=lambda c: None)
    assert out["delivery"] == "turn_started" and out["turnId"] == "turn-x"
    assert calls == [(dst, {"kind": "peer_post", "messageId": out["messageId"]})]

    async def broken(cid, trigger=None, **kw):
        raise st.ServerTurnError("No streaming handler for model 'm'.")
    monkeypatch.setattr(st, "start_server_turn", broken)
    out = await cp.post_to_chat(src, dst, "two", "submit", active_turn_id=lambda c: None)
    assert out["success"] and out["delivery"] == "appended" and out["turnStarted"] is False
    assert "No streaming handler" in out["message"]
    assert _disk(B, dst)["messages"][-1]["peerPost"]["text"] == "two"   # the post was kept


# ── no viewer needed ──────────────────────────────────────────────────────

async def test_a_subscriber_leaving_does_not_cancel_a_server_turn(env, monkeypatch):
    src, dst = env
    monkeypatch.setattr(relay, "_grace_seconds", lambda: 0.02)

    async def come_and_go(cid):
        agen = relay.subscribe(cid)
        await agen.__anext__()
        await agen.aclose()

    # Control: an ordinary turn left without a viewer IS cancelled.
    gate0 = asyncio.Event()

    async def plain():
        yield text("a")
        await gate0.wait()
        yield text("b")
    await relay.start_turn("plain", plain())
    await come_and_go("plain")
    assert (await wait_done("plain"))["end_reason"] == "unwatched"

    gate = asyncio.Event()
    await submit(src, dst, [text("a"), text("b"), DONE], {}, gate=gate, gate_after=1)
    await come_and_go(dst)
    await asyncio.sleep(0.15)
    assert relay.status(dst)["active"] is True
    gate.set()
    assert (await wait_done(dst))["end_reason"] == "completed"
    assert _answer(dst)[0]["content"] == "ab"


# ── how it ended ──────────────────────────────────────────────────────────

async def test_stop_and_supersede_save_the_partial_with_its_status(env):
    src, dst = env
    gate = asyncio.Event()
    await submit(src, dst, [text("partial "), text("never"), DONE], {}, gate=gate, gate_after=1)
    await wait_for(lambda: relay.status(dst)["buffered_frames"] >= 1)
    assert await relay.cancel_turn(dst) is True
    await wait_done(dst)
    (ans,) = _answer(dst)
    assert ans["content"] == "partial " and ans["turnStatus"] == "stopped"

    gate2 = asyncio.Event()
    await submit(src, dst, [text("second "), text("never"), DONE], {}, gate=gate2, gate_after=1)
    first_turn = relay.status(dst)["turn_id"]
    await wait_for(lambda: relay.status(dst)["buffered_frames"] >= 1)

    async def browser_turn():
        yield text("from the browser")
    await relay.start_turn(dst, browser_turn())                 # the user sent a message
    # Not just "a second message exists": the mid-turn checkpoint also
    # writes one, with turnStatus 'streaming'.
    await wait_for(lambda: len(_answer(dst)) == 2 and _answer(dst)[-1]["turnStatus"] != "streaming")
    second = _answer(dst)[-1]
    assert second["content"] == "second " and second["turnStatus"] == "superseded"
    assert second["serverTurn"]["turnId"] == first_turn
    await wait_done(dst)
    assert len(_answer(dst)) == 2                               # the browser's turn is not saved here


async def test_an_error_frame_is_saved_as_an_error_turn(env):
    src, dst = env
    await submit(src, dst, [sse({"error": "throttled", "error_type": "x"}), DONE], {})
    await wait_done(dst)
    (ans,) = _answer(dst)
    assert ans["turnStatus"] == "error" and ans["turnError"] == "throttled"
    assert "throttled" in ans["content"]


async def test_a_turn_that_says_nothing_saves_nothing(env):
    src, dst = env
    await submit(src, dst, [sse({"heartbeat": True, "type": "heartbeat"}), DONE], {})
    await wait_done(dst)
    assert _answer(dst) == []
    assert _disk(B, dst)["messages"][-1]["role"] == "peer"       # control: the post is there


async def test_a_checkpoint_is_written_mid_turn_and_a_deleted_one_stays_deleted(env):
    src, dst = env
    gate = asyncio.Event()
    frames = [text("working"),
              sse({"tool_start": {"tool_id": "t1", "tool_name": "mcp_file_read",
                                  "display_header": "file read: a.py", "args": {"path": "a.py"}}}),
              sse({"tool_result": {"type": "tool_display", "tool_id": "t1",
                                   "tool_name": "mcp_file_read", "result": "x = 1"}}),
              text("after"), DONE]
    await submit(src, dst, frames, {}, gate=gate, gate_after=3)
    # The tool result is saved even though the first text write may still
    # have been in flight when it arrived (a dropped checkpoint here left a
    # turn parked in its next tool call showing only "working").
    partial = await wait_for(lambda: [m for m in _answer(dst) if "x = 1" in m["content"]])
    assert partial[0]["turnStatus"] == "streaming" and partial[0]["content"].startswith("working")
    # The user deletes the partial message while the turn is still running.
    raw = _disk(B, dst)
    raw["messages"] = [m for m in raw["messages"] if not m.get("serverTurn")]
    _write(B, dst, raw)
    gate.set()
    await wait_done(dst)
    assert _answer(dst) == []


# ── the assembler ─────────────────────────────────────────────────────────

def _tool(tid, name, result, **start):
    return [sse({"tool_start": {"tool_id": tid, "tool_name": name, **start}}),
            sse({"tool_result": {"type": "tool_display", "tool_id": tid, "tool_name": name,
                                 "result": result, "verified": True}})]


def test_assembler_tool_block_is_one_the_history_rewrite_reads():
    from app.utils.tool_history_rewrite import _FENCE_RE, rewrite_assistant_text
    asm = st.TurnAssembler()
    for f in [text("Checking.")] + _tool("t1", "run_shell_command", "a.py\nb.py",
                                         args={"command": "ls"}, display_header="x") + [text("Two files.")]:
        asm.feed(f)
    m = _FENCE_RE.search(asm.content)
    assert m and m.group(2) == "mcp_run_shell_command"
    assert m.group(3) == "🔐 Shell: ls" and m.group(5) == "$ ls\na.py\nb.py"
    assert asm.content.startswith("Checking.\n\n````tool:") and asm.content.endswith("````\n\nTwo files.")
    replayed = rewrite_assistant_text(asm.content)
    assert "````tool:" not in replayed and "a.py\nb.py" in replayed and "tool_result" in replayed


def test_assembler_fence_outgrows_backticks_in_the_body_and_caps_the_body():
    asm = st.TurnAssembler()
    for f in _tool("t1", "file_read", "````\ninner\n````"):
        asm.feed(f)
    assert "`````tool:mcp_file_read|🔐 File Read|text\n````\ninner\n````\n`````" in asm.content
    asm = st.TurnAssembler()
    for f in _tool("t2", "file_read", "y" * (st.TOOL_BODY_MAX_CHARS + 50)):
        asm.feed(f)
    assert "(50 more characters not saved)" in asm.content
    assert asm.content.count("y") == st.TOOL_BODY_MAX_CHARS


def test_assembler_rewinds_and_ignores_what_is_not_content():
    asm = st.TurnAssembler()
    asm.feed(text("l0\nl1\nl2 part"))
    assert asm.feed(sse({"type": "continuation_rewind", "rewind_line": 2})) == "rewind"
    assert asm.content == "l0\nl1"
    assert asm.feed(sse({"type": "continuation_rewind", "rewind_line": 99})) is None
    asm.feed(text("\nl2 whole<!-- REWIND_MARKER: 7 -->\n"))
    assert asm.content == "l0\nl1\nl2 whole"                    # marker comments never saved
    assert asm.feed(sse({"type": "rewind", "to_marker": "nope", "content": "x"})) is None
    for junk in ("", "nonsense", sse({"heartbeat": True, "type": "heartbeat"}), DONE,
                 sse({"type": "processing_state", "content": "not text"}),
                 sse({"type": "tool_group_end"})):
        assert asm.feed(junk) is None
    assert asm.content == "l0\nl1\nl2 whole"
    # An internal tool (beads) leaves no block.
    for f in _tool("b1", "bead_create", "{}", is_internal=True):
        asm.feed(f)
    assert "bead_create" not in asm.content


# ── the body ──────────────────────────────────────────────────────────────

def test_history_folds_notes_and_posts_and_needs_something_to_answer():
    note = "[Ziya: this conversation was moved from project “a” to project “b” at t.]"
    post = cp.POST_PREFIX + "“S” (ziya://chat/s) at t.]\n\ndo it"
    raw = {"id": "c", "messages": [
        {"role": "human", "content": "q1"},
        {"role": "assistant", "content": "a1"},
        {"role": "system", "content": note},
        {"role": "system", "content": "local notice", "muted": True},
        {"role": "peer", "content": post, "timestamp": 9},
    ]}
    q, hist = st.history_from_record(raw)
    assert q == post
    assert hist == [{"type": "human", "content": "q1", "images": None, "_timestamp": None},
                    {"type": "ai", "content": "a1\n\n" + note, "images": None, "_timestamp": None}]
    # A post after an unanswered human message joins it: one question, not two human turns.
    raw["messages"] = [{"role": "human", "content": "q1"}, {"role": "peer", "content": post}]
    q, hist = st.history_from_record(raw)
    assert q == "q1\n\n" + post and hist == []
    for msgs in ([], [{"role": "human", "content": "q"}, {"role": "assistant", "content": "a"}],
                 [{"role": "human", "content": "q", "muted": True}]):
        with pytest.raises(st.ServerTurnError):
            st.history_from_record({"id": "c", "messages": msgs})


def test_body_carries_the_pin_and_the_record_prompt():
    raw = {"id": "c", "additionalPrompt": "be brief",
           "messages": [{"role": "human", "content": "q"}]}
    body = st.body_from_record(raw, "/work/p", "opus4.5")
    assert body["config"]["modelSelection"] == {"model": "opus4.5"}
    assert body["config"]["systemPromptAddition"] == "be brief"
    assert body["files"] == [] and body["config"]["files"] == []
    assert st.body_from_record(raw, "/work/p")["config"]["modelSelection"] == {}

    class _P:
        class settings:
            modelPreference = "proj-model"
    assert st.model_pin_for({"modelPreference": "conv-model"}, _P, "p") == "conv-model"
    assert st.model_pin_for({}, _P, "p") == "proj-model"
    assert st.model_pin_for({}, None, "p") is None


# ── seams in code this module depends on ──────────────────────────────────

def test_stream_chunks_takes_the_diff_hold_from_the_body():
    src = (ROOT / "app" / "server.py").read_text()
    start = src.index("async def stream_chunks(body):")
    body = src[start:src.index("yield f\"data: {json.dumps({'done': True})}", start)]
    assert "hold_for_diff_apply=True" not in body
    assert 'hold_for_diff_apply=body.get("config", {}).get("hold_for_diff_apply", True)' in body


def test_tool_can_be_put_behind_the_consent_gate_by_configuration():
    """mode is the consent op, so permissions.json can set submit to ask."""
    from app.mcp.tools.chat_post_tool import ChatPostTool
    from app.utils.consent_gate import declared_mode
    tool = ChatPostTool()
    assert getattr(tool, "consent_op_key", None) == "mode"
    assert declared_mode(tool, "submit") == "off"                 # ungated by default
    assert cp.submit_policy("a", "b") is None


# ── thinking markers ──────────────────────────────────────────────────────
#
# The browser keeps reasoning out of message.content: it writes a positional
# marker and holds the text in tab memory, keyed by a per-turn id
# (frontend/src/utils/thinkingBlocks.ts).  A server-started turn saved no
# markers, and its saved text replaces the browser's, so a tab that watched
# the turn lost its reasoning blocks.  2026-11-20: 16 spawned children each
# put two of their requested paragraphs in thinking and the saved replies
# showed neither where they had been.  The server now writes the same
# markers under an id it tells the browser in a header.  The reasoning
# itself is still never saved.

def think(s):
    return sse({"type": "thinking", "content": s, "timestamp": "1ms"})


THINK_DONE = sse({"type": "thinking", "done": True, "timestamp": "2ms"})


def _marker(tid, n):
    return f"\u27e8THINKING:{tid}:{n}\u27e9"


def test_assembler_places_a_marker_where_each_thinking_block_opened():
    from app.utils.sanitizer_util import _THINKING_MARKER_RE
    asm = st.TurnAssembler("abc123")
    # The shape the children produced: text, tool, thinking, tool, thinking, tool, text.
    frames = ([text("TCP.")] + _tool("t1", "run_shell_command", "", args={"command": "sleep 20"})
              + [think("HTTP/1.1 "), think("keep-alive."), THINK_DONE]
              + _tool("t2", "run_shell_command", "", args={"command": "sleep 20"})
              + [think("SSE."), THINK_DONE, THINK_DONE]          # a redundant close is a no-op
              + _tool("t3", "run_shell_command", "", args={"command": "sleep 20"})
              + [text("done.")])
    for f in frames:
        asm.feed(f)
    c = asm.content
    assert _THINKING_MARKER_RE.findall(c) == [_marker("abc123", 0), _marker("abc123", 1)]
    # One marker per block, however many chunks it arrived in, in the
    # browser's form: blank line, marker, blank line.
    assert f"\n\n{_marker('abc123', 0)}\n\n" in c
    # Each sits between the tool calls it happened between.
    order = [c.index("TCP."), c.index("$ sleep 20"), c.index(_marker("abc123", 0)),
             c.index("$ sleep 20", c.index(_marker("abc123", 0))), c.index(_marker("abc123", 1)),
             c.rindex("$ sleep 20"), c.index("done.")]
    assert order == sorted(order)
    assert c.count("````tool:") == 3
    # The reasoning is not saved.
    assert "keep-alive" not in c and "SSE" not in c


def test_assembler_without_an_id_ignores_thinking_as_before():
    asm = st.TurnAssembler()
    for f in (text("a"), think("secret"), THINK_DONE, text("b")):
        asm.feed(f)
    assert asm.content == "ab"


def test_thinking_alone_is_not_a_change_worth_a_checkpoint():
    asm = st.TurnAssembler("abc123")
    assert asm.feed(think("x")) is None and asm.feed(THINK_DONE) is None
    assert asm.feed(text("y")) == "text"                      # control: text is


def test_a_continuation_rewind_counts_lines_of_the_models_text_not_markers():
    # rewind_line indexes the executor's text, which holds no markers.
    plain, marked = st.TurnAssembler(), st.TurnAssembler("abc123")
    marked.feed(think("hm")); marked.feed(THINK_DONE)
    for asm in (plain, marked):
        asm.feed(text("l0\nl1\nl2 part"))
        assert asm.feed(sse({"type": "continuation_rewind", "rewind_line": 2})) == "rewind"
    assert plain.content == "l0\nl1"
    assert marked.content == f"\n\n{_marker('abc123', 0)}\n\nl0\nl1"
    # A block opened after a rewind takes the next index, as in the browser.
    marked.feed(think("again"))
    assert marked.content.endswith(f"\n\n{_marker('abc123', 1)}\n\n")


async def test_server_turn_saves_markers_under_the_id_its_header_names(env):
    src, dst = env
    seen = {}
    gate = asyncio.Event()
    frames = [think("private reasoning"), THINK_DONE, text("Answer."), DONE]
    out = await submit(src, dst, frames, seen, gate=gate, gate_after=3)
    hdrs = relay.headers_for(dst)
    tid = hdrs[st.THINKING_TURN_ID_HEADER]
    import re
    assert re.fullmatch(r"[a-z0-9]+", tid)                    # what the marker pattern accepts
    assert hdrs[st.SERVER_MESSAGE_ID_HEADER]                  # control: sent beside it
    gate.set()
    await wait_done(dst)
    ans = _answer(dst)[-1]
    assert ans["content"] == f"\n\n{_marker(tid, 0)}\n\nAnswer."
    assert "private reasoning" not in json.dumps(_disk(B, dst))
    assert out["turnId"]


async def test_a_turn_that_only_thinks_saves_nothing(env):
    src, dst = env
    before = len(_disk(B, dst)["messages"])
    await submit(src, dst, [think("hm"), THINK_DONE, DONE], {})
    await wait_done(dst)
    assert _answer(dst) == []
    assert len(_disk(B, dst)["messages"]) == before + 1      # the post itself, nothing more


def test_markers_are_stripped_before_the_text_goes_back_to_a_model():
    from app.utils.sanitizer_util import sanitize_message_content
    asm = st.TurnAssembler(st.new_thinking_turn_id())
    for f in (think("x"), THINK_DONE, text("Answer.")):
        asm.feed(f)
    assert "THINKING:" in asm.content
    assert sanitize_message_content(asm.content).strip() == "Answer."


def test_a_rewind_after_a_tool_call_drops_only_the_cut_off_line():
    # rewind_line is counted in the current model iteration's text; cutting
    # the whole saved message there removed the first iteration and the
    # tool block (tests/test_continuation_rewind.py drives the emitters).
    asm = st.TurnAssembler("abc123")
    for f in [text("Looking.")] + _tool("t1", "run_shell_command", "a.py", args={"command": "ls"}):
        asm.feed(f)
    asm.feed(think("hm")); asm.feed(THINK_DONE)
    before = asm.content
    asm.feed(text("```diff\n+whole\n+part"))
    ev = {"type": "continuation_rewind", "rewind_line": 2, "drop_tail": "\n+part"}
    assert asm.feed(sse(ev)) == "rewind"
    assert asm.content == before + "```diff\n+whole"
    assert "````tool:mcp_run_shell_command" in asm.content and "Looking." in asm.content
    # A tail this message does not end with removes nothing.
    assert asm.feed(sse({**ev, "drop_tail": "\nnot here"})) is None
    assert asm.content == before + "```diff\n+whole"


# ── the sidebar mark follows how the turn ended ───────────────────────────
# hasUnreadResponse alone drew a green check for every ended turn, a stopped
# or failed one included.  unreadOutcome says which mark to draw.

async def test_a_completed_turn_is_marked_complete(env):
    src, dst = env
    await submit(src, dst, [text("all done"), DONE], {})
    await wait_done(dst)
    raw = _disk(B, dst)
    assert _answer(dst)[0]["turnStatus"] == "complete"          # the path ran
    assert raw["hasUnreadResponse"] is True and raw["unreadOutcome"] == "complete"


async def test_a_stopped_turn_is_not_marked_complete(env):
    src, dst = env
    gate = asyncio.Event()
    await submit(src, dst, [text("partial "), text("never"), DONE], {}, gate=gate, gate_after=1)
    await wait_for(lambda: relay.status(dst)["buffered_frames"] >= 1)
    assert await relay.cancel_turn(dst) is True
    await wait_done(dst)
    raw = _disk(B, dst)
    assert _answer(dst)[0]["turnStatus"] == "stopped"
    assert raw["hasUnreadResponse"] is True and raw["unreadOutcome"] == "interrupted"


async def test_a_failed_turn_is_marked_error(env):
    src, dst = env
    await submit(src, dst, [sse({"error": "throttled", "error_type": "x"}), DONE], {})
    await wait_done(dst)
    raw = _disk(B, dst)
    assert raw["hasUnreadResponse"] is True and raw["unreadOutcome"] == "error"


def test_unread_outcome_is_complete_only_for_a_complete_turn():
    assert st.unread_outcome("complete") == "complete"
    assert st.unread_outcome("error") == "error"
    for status in ("stopped", "superseded", "interrupted", "streaming", "", "anything"):
        assert st.unread_outcome(status) == "interrupted"


async def test_a_post_is_marked_posted_not_complete(env):
    src, dst = env
    raw = _disk(B, dst)
    raw["unreadOutcome"] = "error"
    _write(B, dst, raw)
    await cp.post_to_chat(src, dst, "fyi", "context", active_turn_id=lambda c: None)
    after = _disk(B, dst)
    assert after["hasUnreadResponse"] is True and after["unreadOutcome"] == "posted"


async def test_a_turn_a_post_starts_replaces_the_posted_mark(env):
    src, dst = env
    await submit(src, dst, [text("answer"), DONE], {})
    await wait_done(dst)
    raw = _disk(B, dst)
    assert raw["unreadOutcome"] == "complete"


# ── ended by the iteration cap, or with nothing delivered ─────────────────
# stream_chunks forwards the executor's stream_end reason, then sends done.

async def test_a_turn_ended_by_the_iteration_cap_is_not_complete(env):
    src, dst = env
    await submit(src, dst, [text("got this far"),
                            sse({"type": "stream_end", "reason": "max_iterations"}), DONE], {})
    await wait_done(dst)
    (ans,) = _answer(dst)
    assert ans["content"] == "got this far" and ans["turnStatus"] == "interrupted"
    assert _disk(B, dst)["unreadOutcome"] == "interrupted"


async def test_a_bare_stream_end_frame_leaves_the_turn_complete(env):
    src, dst = env
    await submit(src, dst, [text("all of it"), sse({"type": "stream_end"}), DONE], {})
    await wait_done(dst)
    assert _answer(dst)[0]["turnStatus"] == "complete"
    assert _disk(B, dst)["unreadOutcome"] == "complete"


def test_stream_chunks_forwards_the_executors_end_reason():
    """Seam: both places stream_chunks leaves the executor loop on
    stream_end pass a reason on.  Fails until the server.py diff is applied."""
    src = (ROOT / "app" / "server.py").read_text()
    for name in ("chunk", "retry_chunk"):
        at = src.index(f"elif {name}.get('type') == 'stream_end':")
        body = src[at:src.index("break", at)]
        assert f"{name}.get('reason')" in body and "'stream_end'" in body.split("\n", 1)[1]


# ── the server process died mid-turn ──────────────────────────────────────

async def _dead_turn(env, monkeypatch):
    """A server-started turn exactly as a killed process leaves it: the
    chat record ends with the writer's streaming checkpoint and the relay's
    disk record is still active.  Both are produced by the real code, then
    put back after the turn is torn down."""
    import app.agents.chat_turn_store as store
    src, dst = env
    gate = asyncio.Event()
    await submit(src, dst, [text("half an answer"), text("never"), DONE], {},
                 gate=gate, gate_after=1)
    await wait_for(lambda: [m for m in _answer(dst) if m["turnStatus"] == "streaming"])
    await relay._checkpoint_now(relay._turns[dst])
    chat_path = get_project_dir(B) / "chats" / f"{dst}.json"
    status_path = store._path(dst, store._STATUS_SUFFIX)
    chat_bytes, status_bytes = chat_path.read_bytes(), status_path.read_bytes()
    assert json.loads(status_bytes)["active"] is True
    await relay.cancel_turn(dst)
    await wait_done(dst)
    # The relay's last checkpoint is written after the turn reads as done.
    await wait_for(lambda: json.loads(status_path.read_text())["active"] is False)
    chat_path.write_bytes(chat_bytes)
    status_path.write_bytes(status_bytes)
    # The post that started the turn marked the row; the user has read it.
    raw = _disk(B, dst)
    raw["hasUnreadResponse"] = False
    raw.pop("unreadOutcome", None)
    _write(B, dst, raw)
    relay._reset_for_tests()
    monkeypatch.setattr(relay, "_BOOT_ID", "a-later-boot")
    return dst, store


async def test_boot_sweep_marks_a_turn_the_dead_process_left_running(env, monkeypatch):
    dst, store = await _dead_turn(env, monkeypatch)
    before = _disk(B, dst)
    assert before["hasUnreadResponse"] is not True          # the bug: no mark at all
    assert _answer(dst)[0]["turnStatus"] == "streaming"

    assert st.mark_interrupted_server_turns() == [dst]
    after = _disk(B, dst)
    (ans,) = _answer(dst)
    assert ans["turnStatus"] == "interrupted" and ans["content"] == "half an answer"
    assert after["hasUnreadResponse"] is True and after["unreadOutcome"] == "interrupted"
    assert after["_version"] > before["_version"]
    rec = store.load_status(dst)
    assert rec["active"] is False and rec["end_reason"] == "server_restart"
    assert relay.status(dst)["interrupted"] is True

    # Once per turn: read it, restart again, and it is not marked again.
    read = _disk(B, dst)
    read["hasUnreadResponse"] = False
    _write(B, dst, read)
    assert st.mark_interrupted_server_turns() == []
    assert _disk(B, dst)["hasUnreadResponse"] is False


async def test_boot_sweep_leaves_turns_that_may_still_be_running(env, monkeypatch):
    import os
    dst, store = await _dead_turn(env, monkeypatch)
    status_path = store._path(dst, store._STATUS_SUFFIX)
    rec = json.loads(status_path.read_text())

    def put(**over):
        status_path.write_text(json.dumps({**rec, **over}))

    put(boot_id="a-later-boot")                 # this process's own turn
    assert st.mark_interrupted_server_turns() == []
    put(pid=os.getppid())                       # another server, still alive
    assert st.mark_interrupted_server_turns() == []
    put(server_authored=False)                  # a browser's turn: it replays it
    assert st.mark_interrupted_server_turns() == []
    assert _answer(dst)[0]["turnStatus"] == "streaming"
    put()                                       # control: the record as it was
    assert st.mark_interrupted_server_turns() == [dst]


def test_the_server_runs_the_boot_sweep_at_startup():
    """Fails until the server.py diff is applied."""
    src = (ROOT / "app" / "server.py").read_text()
    lifespan = src[src.index("async def lifespan(app: FastAPI):"):src.index("lifespan=lifespan,")]
    assert "mark_interrupted_server_turns" in lifespan.split("\n    yield\n")[0]
