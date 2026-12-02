"""Holding a refused turn open for the recovery card
(app/utils/overflow_hold.py, design/context-overflow-recovery.md step 4).

The first half drives the pieces; the last tests drive the real streaming
loop (harness in tests/test_await_diff_apply.py): a request refused after a
tool call is held, the answer arrives the way the API route delivers it, and
the request the provider receives next has the chosen turn and file gone.
"""
import asyncio
import copy
import inspect
import os
import sys

import pytest

sys.path.insert(0, os.path.dirname(__file__))
import test_await_diff_apply as h  # noqa: E402

from app.providers.base import ErrorEvent, ErrorType, StreamEnd, TextDelta  # noqa: E402
from app.utils import handoff_prelude as hp  # noqa: E402
from app.utils import overflow_hold as oh  # noqa: E402
from app.utils import overflow_resend as orr  # noqa: E402
from app.utils import tool_history_rewrite as thr  # noqa: E402

SYSTEM = ("Intro.\nFile: <filepath>\nexample\n\n"
          "File: a.py\n[001 ] aaa\n[002 ] File: not a header\n\n"
          "File: dir/b c.py\n[001 ] bbb\n\n"
          "File: last.py\n[001 ] zzz\n\n\n<!-- TEMPLATE EXAMPLE END -->\nCodebase ends here.\nRules follow.")

RECORD = {
    "limit": 1000, "attempts": [{"iteration": 1, "tokens": 1010, "outcome": "refused"}],
    "options": [
        {"id": "remove_auto_files", "items": [{"path": "last.py", "tokens": 30}]},
        {"id": "remove_selected_files", "items": [{"path": "a.py", "tokens": 20},
                                                  {"path": "dir/b c.py", "tokens": 10}]},
        {"id": "mute_turns", "items": [{"turn": 1, "tokens": 400}, {"turn": 2, "tokens": 50}]},
    ],
}


@pytest.fixture(autouse=True)
def _clean(monkeypatch):
    monkeypatch.setattr(orr, "_chars_per_token", lambda tokens, chars: 4.0)
    monkeypatch.setattr(oh, "POLL_S", 0.01)

    def wipe():
        oh._reset_for_tests()
        orr._reset_for_tests()
        hp.clear_pressure_cache()
        thr.clear_fold_savings()
    wipe()
    yield
    wipe()


def conv():
    return [
        {"role": "user", "content": "turn one " + "x" * 3000},
        {"role": "assistant", "content": "answer one"},
        {"role": "user", "content": "turn two"},
        {"role": "assistant", "content": "answer two"},
        {"role": "user", "content": "the question"},
        {"role": "assistant", "content": [
            {"type": "thinking", "thinking": "t", "signature": "s"},
            {"type": "tool_use", "id": "t1", "name": "read", "input": {}}]},
        {"role": "user", "content": [{"type": "tool_result", "tool_use_id": "t1", "content": "r"}]},
    ]


# ── pieces ────────────────────────────────────────────────────────────────

def test_a_files_section_is_cut_and_nothing_else():
    out, removed, chars = oh.strip_files(SYSTEM, ["a.py", "last.py", "missing.py", "<filepath>x"])
    assert removed == ["a.py", "last.py"] and chars == len(SYSTEM) - len(out)
    assert "aaa" not in out and "zzz" not in out and "File: not a header" not in out
    assert "File: dir/b c.py\n[001 ] bbb\n\n" in out and "File: <filepath>\nexample" in out
    assert out.endswith("<!-- TEMPLATE EXAMPLE END -->\nCodebase ends here.\nRules follow.")
    # Block form; the input is untouched.
    blocks = [{"type": "text", "text": SYSTEM, "cache_control": {"type": "ephemeral"}}]
    out, removed, _ = oh.strip_files(blocks, ["dir/b c.py"])
    assert removed == ["dir/b c.py"] and "bbb" not in out[0]["text"] and out[0]["cache_control"]
    assert blocks[0]["text"] == SYSTEM
    # A last section with no end marker after it is left alone.
    assert oh.strip_files("File: only.py\nbody that runs to the end", ["only.py"])[1] == []


def test_muting_removes_whole_turns_and_never_the_one_in_progress():
    c = conv()
    done, chars = oh.mute_turns(c, [1, 3, 9])
    assert done == [1] and chars > 3000
    assert [m["content"] for m in c[:3]] == ["turn two", "answer two", "the question"]
    assert c[-1]["content"][0]["tool_use_id"] == "t1"            # the turn's own work stays


def test_an_answer_is_reduced_to_what_the_card_offered():
    got = oh.normalize({"action": "resume", "muteTurns": [2, 7, "1"], "removeAutoFiles": True,
                        "removeFiles": ["a.py", "/etc/passwd", "a.py"]}, RECORD)
    assert got == {"action": "resume", "muteTurns": [2], "removeFiles": ["a.py", "last.py"],
                   "savedTokens": 50 + 20 + 30}
    with pytest.raises(ValueError):
        oh.normalize({"action": "delete everything"}, RECORD)
    hold = oh.open_hold("c", RECORD)
    assert oh.answer("nope", {"action": "dismiss"}) is None
    assert oh.answer(hold.id, {"action": "dismiss"})["action"] == "dismiss"
    assert oh.answer(hold.id, {"action": "resume"}) is None       # answered once
    second = oh.open_hold("c", RECORD)                           # a new hold closes the old
    assert hold.closed and oh.open_for("c") is second


async def _drain(gen):
    return [e async for e in gen]


async def _held(c, system, answer_with=None, **kw):
    chunk = {"type": "error", "recovery": RECORD}
    task = asyncio.ensure_future(_drain(oh.hold_turn("c", c, system, chunk, **kw)))
    if answer_with is not None:
        for _ in range(200):
            await asyncio.sleep(0.005)
            if oh.open_for("c"):
                break
        assert oh.answer(oh.open_for("c").id, answer_with)
    return await asyncio.wait_for(task, 5)


@pytest.mark.asyncio
async def test_resume_applies_the_choices_and_says_what_was_done():
    c = conv()
    events = await _held(c, SYSTEM, {"action": "resume", "muteTurns": [1], "removeFiles": ["a.py"]})
    assert [e.get("state") for e in events if e["type"] == oh.EVENT] == ["opened", "closed"]
    assert events[0]["recovery"] is RECORD and events[0]["hold_id"]
    d = events[-1]
    assert d["type"] == oh.DECISION and d["resume"] and not d["quiet"]
    assert "aaa" not in d["system_content"] and c[0]["content"] == "turn two"
    assert [b["type"] for b in c[3]["content"]] == ["tool_use"]   # signed thinking is gone
    assert "muted 1 earlier turn and removed 1 file" in d["line"]
    assert thr.strip_context_notices("x" + d["line"] + "y") == "x\n\ny"
    # The model is told what left, as it is after a shed or a tool move.
    note = c[-1]["content"][-1]["text"]
    assert note.startswith("[System:") and "earlier turn 1 were muted" in note
    assert "file a.py were removed" in note and "do not refer to them" in note
    # The hold is on the turn's attempt history, so a second refusal's
    # record shows it and the cap counts it.
    assert orr.attempt_history("c") == [
        {"iteration": 1, "tokens": 1010, "outcome": "refused", "recovery": "hold:mute+files"}]
    assert oh.holds_this_turn("c") == 1


@pytest.mark.asyncio
async def test_holds_are_capped_per_turn():
    for _ in range(oh.MAX_HOLDS_PER_TURN):
        orr.record_attempt("c", 1, 1010, "hold:mute")
    c, before = conv(), conv()
    events = await _held(c, SYSTEM, None)
    assert events == [{"type": oh.DECISION, "resume": False, "quiet": False, "outcome": "hold_limit"}]
    assert c == before and oh.open_for("c") is None
    # Folds and sheds do not count against it.
    orr._reset_for_tests()
    for _ in range(oh.MAX_HOLDS_PER_TURN):
        orr.record_attempt("c", 1, 1010, "fold+shed_results")
    events = await _held(c, SYSTEM, {"action": "dismiss"})
    assert events[-1]["outcome"] == "dismiss"


@pytest.mark.asyncio
async def test_every_other_ending_leaves_the_turn_as_it_was():
    for kw, ans, outcome, quiet in (
            ({}, {"action": "handoff"}, "handoff", True),
            ({}, {"action": "dismiss"}, "dismiss", False),
            ({}, {"action": "resume"}, "nothing_applied", False),
            ({"cancel_requested": lambda: True}, None, "cancelled", False),
            ({"ttl_s": 0.05}, None, "expired", False)):
        oh._reset_for_tests()
        c, before = conv(), conv()
        d = (await _held(c, SYSTEM, ans, **kw))[-1]
        assert (d["outcome"], d["resume"], d["quiet"]) == (outcome, False, quiet), outcome
        assert c == before and oh.open_for("c") is None


# ── through the streaming loop ────────────────────────────────────────────

REFUSED = "prompt is too long: 1010 tokens > 1000 maximum"
OK = [TextDelta(content="Recovered."), StreamEnd(stop_reason="end_turn")]


def refusal():
    return [ErrorEvent(message=REFUSED, error_type=ErrorType.CONTEXT_LIMIT)]


def history():
    """History with one foldable hunt, prepared as build_messages does.  The
    first refusal is recovered by folding it; the request after that is the
    turn's second (iteration 1), with nothing left to fold or shed."""
    from tests.test_tributary_fold import A, GATED, H, _quest
    hist = [H("q0"), A(_quest()), H("q1 " + "k" * 3000), A("a1"), H("q2"), A("a2")]
    out = thr.rewrite_tool_history(hist, elide_redundant=True, fold=GATED, conversation_id=h.CONV)
    conv = [{"role": "user" if m["type"] == "human" else "assistant", "content": m["content"]}
            for m in out]
    return conv + [{"role": "user", "content": [{"type": "text", "text": "Go"}]}]


def said(events):
    return "".join(e.get("content", "") for e in events if e.get("type") == "text")


def flat(conv):
    return "".join(str(m.get("content")) for m in conv)


def _answering(body):
    async def during(_provider):
        for _ in range(600):
            await asyncio.sleep(0.01)
            hold = oh.open_for(h.CONV)
            if hold:
                assert oh.answer(hold.id, body)
                return
        raise AssertionError("the turn was never held")
    return during


@pytest.mark.asyncio
async def test_a_held_turn_resumes_with_the_chosen_turn_gone():
    """Fails until the executor diff is applied."""
    provider, events = await h._run(
        [refusal(), refusal(), OK],
        _answering({"action": "resume", "muteTurns": [2]}), history=history())
    assert len(provider.calls) == 3, "the turn ended instead of being held and resumed"
    assert "kkkkkkkk" in flat(provider.calls[1])                 # control: it was sent
    assert "kkkkkkkk" not in flat(provider.calls[2]) and "a1" not in flat(provider.calls[2])
    assert "tributary tb-" in flat(provider.calls[2])            # the earlier fold is kept
    states = [e.get("state") for e in events if e.get("type") == oh.EVENT]
    assert states == ["opened", "closed"]
    opened = next(e for e in events if e.get("type") == oh.EVENT)
    assert opened["recovery"]["outcome"] == "card"
    assert not [e for e in events if e.get("type") == "error"]
    assert "muted 1 earlier turn" in said(events) and said(events).rstrip().endswith("Recovered.")
    assert not hp.pop_context_overflow(h.CONV)


@pytest.mark.asyncio
async def test_a_resume_refused_again_is_held_again_with_the_history():
    """Second refusal after a resume: the card shows every attempt and what
    was done about each, and the model has been told what the first resume
    removed."""
    answers = iter([{"action": "resume", "muteTurns": [2]}, {"action": "dismiss"}])

    async def during(_provider):
        for body in answers:
            for _ in range(600):
                await asyncio.sleep(0.01)
                hold = oh.open_for(h.CONV)
                if hold:
                    assert oh.answer(hold.id, body)
                    break
            else:
                raise AssertionError("the turn was never held")
            await asyncio.sleep(0.05)
    provider, events = await h._run([refusal(), refusal(), refusal(), OK], during, history=history())
    assert len(provider.calls) == 3
    assert "earlier turn 2 were muted" in flat(provider.calls[2])    # the model was told
    opened = [e for e in events if e.get("type") == oh.EVENT and e.get("state") == "opened"]
    assert len(opened) == 2
    attempts = opened[1]["recovery"]["attempts"]
    assert [a["recovery"] for a in attempts[:-1]] == ["fold", "hold:mute"]
    assert [a["outcome"] for a in attempts] == ["refused"] * 3
    error, = [e for e in events if e.get("type") == "error"]
    assert len(error["recovery"]["attempts"]) == 3


@pytest.mark.asyncio
@pytest.mark.parametrize("action,errors", [("dismiss", 1), ("handoff", 0)])
async def test_a_held_turn_that_is_not_resumed_ends(action, errors):
    """Fails until the executor diff is applied."""
    provider, events = await h._run(
        [refusal(), refusal(), OK], _answering({"action": action}), history=history())
    assert len(provider.calls) == 2
    got = [e for e in events if e.get("type") == "error"]
    assert len(got) == errors
    if errors:
        assert got[0]["recovery"]["outcome"] == "card"           # the card stays, as before


def test_the_executor_holds_before_it_surfaces_the_error():
    """Fails until the executor and server diffs are applied."""
    from app.streaming_tool_executor import StreamingToolExecutor
    src = inspect.getsource(StreamingToolExecutor._stream_with_tools_impl)
    at = src.index("overflow_hold.hold_turn(")
    assert src.index("overflow_collect.error_chunk(") < at
    after = src[at:at + 1800]
    assert "overflow_hold.DECISION" in after and "non_retryable_error_surfaced = False" in after
    assert "thinking_signature_retry_pending = True" in after
    import app.server as server
    assert "'context_recovery'" in inspect.getsource(server)
