"""The unattended recovery ladder (app/utils/overflow_unattended.py,
design/context-overflow-recovery.md step 5).

Real chat records under a temp ZIYA_HOME (the fixtures of
tests/test_server_turn.py), the real planner and collector; only the model
is replaced.  Seams: a refused server-started turn -> the plan is applied on
the live request AND on the record -> the request is sent again; or the
continuation carries a trimmed file set; or the parent is told.
"""
import asyncio
import inspect
import json
import os
import sys

import pytest

sys.path.insert(0, os.path.dirname(__file__))
import test_await_diff_apply as h  # noqa: E402

from app.providers.base import ErrorEvent, ErrorType, StreamEnd, TextDelta  # noqa: E402
from app.utils import auto_handoff as ah  # noqa: E402
from app.utils import chat_spawn as sp  # noqa: E402
from app.utils import handoff_prelude as hp  # noqa: E402
from app.utils import overflow_resend as orr  # noqa: E402
from app.utils import overflow_unattended as ou  # noqa: E402
from app.utils import tool_history_rewrite as thr  # noqa: E402
from app.utils.paths import get_project_dir, get_ziya_home  # noqa: E402
from app.utils.tool_history_rewrite import rewrite_tool_history  # noqa: E402

from tests.test_auto_handoff import start  # noqa: E402
from tests.test_server_turn import B, _disk, _write, env, wait_done  # noqa: E402,F401
from tests.test_spawn_join import _spawn_reporting  # noqa: E402
from tests.test_tributary_fold import A, GATED, H, _quest  # noqa: E402

REFUSED = "prompt is too long: {tokens} tokens > 1000 maximum"


@pytest.fixture(autouse=True)
def _clean(monkeypatch):
    monkeypatch.setattr(orr, "_chars_per_token", lambda tokens, chars: 4.0)

    def wipe():
        orr._reset_for_tests()
        ah._reset_for_tests()
        sp._reset_for_tests()
        hp.clear_pressure_cache()
        thr.clear_fold_savings()
    wipe()
    yield
    wipe()


@pytest.fixture
def world(env, tmp_path):
    """Project B rooted at a real directory, its conversation server-started."""
    _src, cid = env
    root = tmp_path / "B"
    root.mkdir()
    pj = get_project_dir(B) / "project.json"
    doc = json.loads(pj.read_text())
    doc["path"] = str(root)
    pj.write_text(json.dumps(doc))
    idx = get_ziya_home() / "projects" / "_path_index.json"
    if idx.exists():
        idx.unlink()
    sp.note_turn_files(cid, [], server_started=True)
    return cid, root


def live(cid, hist):
    out = rewrite_tool_history(hist, elide_redundant=True, fold=GATED, conversation_id=cid)
    return [{"role": "user" if m["type"] == "human" else "assistant", "content": m["content"]}
            for m in out]


def tool_round(conv, body):
    conv.append({"role": "assistant", "content": [
        {"type": "thinking", "thinking": "t", "signature": "sig"},
        {"type": "tool_use", "id": f"t{len(conv)}", "name": "read", "input": {}}]})
    conv.append({"role": "user", "content": [
        {"type": "tool_result", "tool_use_id": f"t{len(conv) - 1}", "content": body}]})


def flat(conv):
    return "".join(str(m.get("content")) for m in conv)


def notice(conv):
    last = conv[-1]["content"]
    return last if isinstance(last, str) else last[-1].get("text", "")


# ── applied ───────────────────────────────────────────────────────────────

@pytest.mark.asyncio
async def test_fold_and_files_to_handles_are_applied_to_the_request_and_the_record(world):
    cid, root = world
    (root / "w.py").write_text("y = 2\n" * 700)
    raw = _disk(B, cid)
    raw["additionalFiles"] = ["w.py"]
    raw["_autoAddedFiles"] = ["w.py"]
    _write(B, cid, raw)
    conv = live(cid, [H("q0"), A(_quest()), H("q1"), A("a1"), H("q2"), A("a2")])
    conv.append({"role": "user", "content": "go"})
    tool_round(conv, "small")
    system = "Intro.\n\nFile: w.py\n" + "[001 ] y = 2\n" * 700 + "\n\nCodebase ends here.\n"

    out = await ou.recover(cid, conv, 2, REFUSED.format(tokens=2800), system_content=system,
                           project_root=str(root), server_turn=True)
    assert out["action"] == "resume"
    kinds = [s["kind"] for s in out["record"]["steps"]]
    assert kinds[:2] == ["fold", "files_to_handles"] and out["record"]["outcome"] == "applied"
    # The live request: the hunt folded, the file's section gone.
    assert "tributary tb-" in flat(conv) and "grep line 007" not in flat(conv)
    assert "y = 2" not in out["system_content"] and "Codebase ends here." in out["system_content"]
    # Signed thinking after the change is gone; the model is told.
    assert [b["type"] for b in conv[-2]["content"]] == ["tool_use"]
    note = notice(conv)
    assert "working unattended" in note and "folded 1 older tool result" in note
    assert "set aside added file(s) as handles: w.py" in note
    # The record: w.py is a handle, no longer a file, so the next turn agrees.
    rec = _disk(B, cid)
    assert rec["additionalFiles"] == [] and rec["_autoAddedFiles"] == []
    assert rec["_contextHandles"]["w.py"]["reason"] == "overflow"
    assert rec["_contextHandles"]["w.py"]["owner"] == "auto"
    # Bookkeeping: the attempt, the line, the overflow flag.
    assert orr.attempt_history(cid)[-1]["recovery"] == "unattended:fold+files_to_handles"
    assert "Context Recovery" in out["line"] and "Working unattended" in out["line"]
    assert thr.strip_context_notices("a" + out["line"] + "b") == "a\n\nb"
    assert not hp.pop_context_overflow(cid)


@pytest.mark.asyncio
async def test_muting_removes_the_turn_from_the_request_and_marks_it_on_the_record(world):
    cid, root = world
    big = "q1 " + "k" * 20_000
    raw = _disk(B, cid)
    raw["messages"] = [
        {"id": "m0", "role": "human", "content": "q0", "timestamp": 1},
        {"id": "m1", "role": "assistant", "content": "a0", "timestamp": 2},
        {"id": "m2", "role": "human", "content": big, "timestamp": 3},
        {"id": "m3", "role": "assistant", "content": "a1", "timestamp": 4},
        {"id": "m4", "role": "human", "content": "q2", "timestamp": 5},
        {"id": "m5", "role": "assistant", "content": "a2", "timestamp": 6},
    ]
    _write(B, cid, raw)
    conv = live(cid, [H("q0"), A("a0"), H(big), A("a1"), H("q2"), A("a2")])
    conv.append({"role": "user", "content": "go"})
    tool_round(conv, "small")

    out = await ou.recover(cid, conv, 1, REFUSED.format(tokens=1400), system_content="S" * 400,
                           project_root=str(root), server_turn=True)
    assert out["action"] == "resume"
    assert [s["kind"] for s in out["record"]["steps"]] == ["mute"]
    assert "kkkk" not in flat(conv) and "q2" in flat(conv)
    assert "muted earlier turn(s) 2" in notice(conv)
    muted = [m["id"] for m in _disk(B, cid)["messages"] if m.get("muted")]
    assert muted == ["m2", "m3"]


@pytest.mark.asyncio
async def test_a_turn_a_person_sent_or_a_background_turn_is_left_alone(world):
    cid, root = world
    conv = live(cid, [H("q0"), A("a0"), H("q1 " + "k" * 20_000), A("a1")])
    conv.append({"role": "user", "content": "go"})
    before = json.dumps(conv)
    for kw in ({"server_turn": False}, {"server_turn": True, "background": True}):
        assert await ou.recover(cid, conv, 1, REFUSED.format(tokens=1400), project_root=str(root),
                                **kw) is None
    assert json.dumps(conv) == before
    # Control: read from what stream_chunks reported, it acts.
    out = await ou.recover(cid, conv, 1, REFUSED.format(tokens=1400), project_root=str(root))
    assert out and out["action"] == "resume"


# ── handoff with a trimmed file set ───────────────────────────────────────

@pytest.mark.asyncio
async def test_when_room_cannot_be_made_the_continuation_carries_the_files_that_fit(world):
    cid, root = world
    (root / "big.py").write_text("x = 1\n" * 1200)
    (root / "small.py").write_text("x = 1\n" * 120)
    raw = _disk(B, cid)
    raw["_selectedFiles"] = ["big.py", "small.py"]
    raw["_fileTouches"] = {"small.py": 2}
    _write(B, cid, raw)
    # This turn's own earlier tool output is neither foldable nor sheddable.
    conv = [{"role": "user", "content": "go"}]
    tool_round(conv, "r" * 40_000)
    tool_round(conv, "tiny")

    out = await ou.recover(cid, conv, 2, REFUSED.format(tokens=12_000), system_content="S" * 400,
                           project_root=str(root), server_turn=True)
    assert out["action"] == "handoff" and out["files"] == ["small.py"]
    assert out["record"]["outcome"] == "handoff"
    assert "rrrr" in flat(conv), "the in-place rungs are not applied on this path"
    # The automatic handoff then carries exactly that set.
    child = await ah.hand_off(cid, "forced", start_turn=start())
    assert child is not None
    assert "small.py" in child["additionalFiles"] and "big.py" not in child["additionalFiles"]
    # Used once: the next handoff of this conversation falls back to the selection.
    assert cid not in ah._handoff_files


# ── stop and report ───────────────────────────────────────────────────────

@pytest.mark.asyncio
async def test_when_nothing_fits_the_parent_is_told_and_the_turn_is_not_continued(env):
    _src, parent = env
    _out, (c1, _c2) = await _spawn_reporting(parent)
    sp.note_turn_files(c1, [], server_started=True)
    conv = [{"role": "user", "content": "go"}]
    tool_round(conv, "r" * 40_000)
    tool_round(conv, "tiny")
    # Fixed overhead alone is over the window: no continuation would start.
    out = await ou.recover(c1, conv, 2, REFUSED.format(tokens=12_000), system_content="S" * 8000,
                           server_turn=True)
    assert out["action"] == "stop" and out["reported"] is True
    assert out["record"]["outcome"] == "stopped"
    posts = [m for m in _disk(B, parent)["messages"]
             if (m.get("peerPost") or {}).get("fromChatId") == c1]
    assert len(posts) == 1
    text = posts[0]["content"]
    assert "could not continue" in text and "12,000 of 1,000 tokens" in text
    assert '"outcome": "stopped"' in text
    # after_turn does not hand it off: it was reported, not continued.
    hp.record_context_overflow(c1, REFUSED.format(tokens=12_000), 1000)
    assert await ah.after_turn(c1, None, server_turn=True, start_turn=start()) is None
    assert not _disk(B, c1).get("handedOffTo")


@pytest.mark.asyncio
async def test_a_root_conversation_with_no_parent_still_stops_cleanly(world):
    cid, _root = world
    conv = [{"role": "user", "content": "go"}]
    tool_round(conv, "r" * 40_000)
    tool_round(conv, "tiny")
    out = await ou.recover(cid, conv, 2, REFUSED.format(tokens=12_000), system_content="S" * 8000,
                           server_turn=True)
    assert out["action"] == "stop" and out["reported"] is False
    assert ah._turns[cid].stopped


def test_the_report_names_the_figures_and_carries_the_record():
    rec = {"limit": 1000, "attempts": [{"iteration": 2, "tokens": 12_000, "outcome": "refused"}],
           "breakdown": {"toolOutputThisTurn": 10_000, "chat": 1_000, "filesSelected": 0},
           "recommendation": {"because": "tool output is most of the prompt"}, "outcome": "stopped"}
    text = ou.report_text(rec, "Child one", "ziya://chat/c1")
    assert text.startswith("[Ziya: context overflow")
    assert "\u201cChild one\u201d (ziya://chat/c1)" in text and "12,000 of 1,000 tokens" in text
    assert "Tool output is most of the prompt." in text
    assert "this turn's tool output 10k, chat 1k" in text and "files the user selected" not in text
    assert json.loads(text.split("```json\n", 1)[1].rsplit("\n```", 1)[0]) == rec


# ── through the streaming loop ────────────────────────────────────────────

OK = [TextDelta(content="Carried on."), StreamEnd(stop_reason="end_turn")]


def refusal():
    return [ErrorEvent(message=REFUSED.format(tokens=1010), error_type=ErrorType.CONTEXT_LIMIT)]


def history():
    hist = [H("q0"), A(_quest()), H("q1 " + "k" * 3000), A("a1"), H("q2"), A("a2")]
    out = thr.rewrite_tool_history(hist, elide_redundant=True, fold=GATED, conversation_id=h.CONV)
    conv = [{"role": "user" if m["type"] == "human" else "assistant", "content": m["content"]}
            for m in out]
    return conv + [{"role": "user", "content": [{"type": "text", "text": "Go"}]}]


def said(events):
    return "".join(e.get("content", "") for e in events if e.get("type") == "text")


@pytest.mark.asyncio
async def test_a_server_started_turn_mutes_and_carries_on_without_a_card_or_a_handoff():
    """Fails until the executor diff is applied.  The first refusal is
    recovered by folding; the second has nothing left to fold, and before
    this the turn went to the shed-and-handoff path."""
    sp.note_turn_files(h.CONV, [], server_started=True)
    provider, events = await h._run([refusal(), refusal(), OK], None, history=history())
    assert len(provider.calls) == 3, "the turn did not resume"
    assert "kkkkkkkk" in flat(provider.calls[1])
    third = flat(provider.calls[2])
    assert "kkkkkkkk" not in third and "working unattended" in third and "muted earlier turn" in third
    assert "tributary tb-" in third
    assert not [e for e in events if e.get("type") in ("error", "context_recovery")]
    text = said(events)
    assert "Working unattended" in text and text.rstrip().endswith("Carried on.")
    assert not _disk_or_none(h.CONV)


def _disk_or_none(cid):
    try:
        return sp._load(cid)
    except Exception:  # noqa: BLE001
        return None


def test_the_executor_runs_the_ladder_between_recovery_and_the_handoff_path():
    """Fails until the executor diff is applied."""
    from app.streaming_tool_executor import StreamingToolExecutor
    src = inspect.getsource(StreamingToolExecutor._stream_with_tools_impl)
    at = src.index("overflow_unattended.recover(")
    assert src.rindex("overflow_resend.recover_async(", 0, at) < at < src.index("auto_handoff.on_rejection(")
    after = src[at:src.index("auto_handoff.on_rejection(", at)]
    assert "_un['action'] == 'resume'" in after and "thinking_signature_retry_pending = True" in after
    # A stopped turn is reported, not handed off.
    assert "_un['action'] == 'stop'" in src[at:src.index("auto_handoff.on_rejection(", at) + 200]
