"""Mid-turn recovery of a refused request (app/utils/overflow_resend.py,
design/context-overflow-recovery.md step 2).

Seams, in order: rewrite_tool_history stashes what is still foldable ->
the provider-format message list the executor sends holds those spans ->
recover() folds them in place -> the executor re-sends.  The first three
are driven for real (build_messages_for_streaming and the executor's own
message conversion); the last is checked on the executor's source.
"""
import copy
import inspect

import pytest

from app.utils import handoff_prelude as hp
from app.utils import overflow_resend as orr
from app.utils import tool_history_rewrite as thr
from app.utils.tool_history_rewrite import rewrite_tool_history

from tests.test_tributary_fold import (
    A, FINAL, GATED, H, _big, _quest, _read, _shell,
)

CID = "conv-overflow-resend"


@pytest.fixture(autouse=True)
def _clean(monkeypatch):
    monkeypatch.delenv("ZIYA_OVERFLOW_RECOVERY", raising=False)
    monkeypatch.setattr(orr, "_chars_per_token", lambda tokens, chars: 4.0)
    orr._reset_for_tests()
    hp.clear_pressure_cache()
    thr.clear_fold_savings()
    yield
    orr._reset_for_tests()
    hp.clear_pressure_cache()
    thr.clear_fold_savings()


def quest(tag, final):
    return ("Looking.\n\n" + _shell(f"grep {tag}", _big(tag + "g")) + "\n\nNarrowing.\n\n"
            + _shell(f"sed {tag}", _big(tag + "s")) + "\n\n" + final)


def _two_quests():
    """Two foldable turns with different tool output.  (Identical output
    would make the first an elided duplicate pointing at the second, and
    the second is then not offered for folding.)"""
    return [H("q0"), A(quest("a", "first answer")), H("q1"), A(quest("b", "second answer")),
            H("q2"), A("a2"), H("q3"), A("a3")]


def refusal(tokens, limit=1000):
    return f"prompt is too long: {tokens} tokens > {limit} maximum"


def need_tokens_for(chars):
    """Refused size whose need is exactly ``chars`` characters."""
    return int(0.95 * 1000 + chars / (4.0 * orr.SAFETY))


def live(history, question="q-now"):
    """Provider-format list as the executor holds it: rewritten history,
    then the question."""
    out = rewrite_tool_history(history, elide_redundant=True, fold=GATED, conversation_id=CID)
    conv = [{"role": "user" if m["type"] == "human" else "assistant", "content": m["content"]}
            for m in out]
    return conv + [{"role": "user", "content": question}]


def tool_round(conv, body):
    """One more iteration of the turn: a reply with a call, and its result."""
    conv.append({"role": "assistant", "content": [
        {"type": "thinking", "thinking": "t", "signature": "sig"},
        {"type": "tool_use", "id": f"t{len(conv)}", "name": "read", "input": {}}]})
    conv.append({"role": "user", "content": [
        {"type": "tool_result", "tool_use_id": f"t{len(conv) - 1}", "content": body}]})


def texts(conv):
    return [m["content"] for m in conv if m["role"] == "assistant" and isinstance(m["content"], str)]


# ── fold ──────────────────────────────────────────────────────────────────

def test_the_real_message_list_is_folded_in_place_and_the_handle_recalls(monkeypatch):
    from app.server import build_messages_for_streaming
    from app.streaming_tool_executor import StreamingToolExecutor
    monkeypatch.setattr(thr, "resolve_fold_settings", lambda *a, **k: GATED)
    hist = [H("q0"), A(_quest()), H("q1"), A("a1"), H("q2"), A("a2")]
    msgs = build_messages_for_streaming("q3", hist, [], CID)
    exe = StreamingToolExecutor.__new__(StreamingToolExecutor)
    conv, system = exe._build_conversation_from_messages(msgs)
    before = "".join(str(m["content"]) for m in conv)
    assert "grep line 007" in before and "tributary tb-" not in before      # control

    out = orr.recover(CID, conv, 0, refusal(1010), system_content=system, server_turn=False)
    after = "".join(str(m["content"]) for m in conv)
    assert "grep line 007" not in after and FINAL in after
    handle = thr.classify_fold(_quest(), GATED).handle
    assert f"tributary {handle}" in after                     # recall_tributary resolves it
    assert [s["kind"] for s in out["steps"]] == ["fold"] and out["steps"][0]["items"] == [handle]
    assert out["tokens"] == 1010 and out["projectedTokens"] < 1010
    # Next turn's gate reads the saving; the user's line is never replayed.
    assert thr._fold_savings[CID] > 1000
    assert "Context Recovery" in out["line"]
    assert thr.strip_context_notices("answer" + out["line"] + "more") == "answer\n\nmore"


def test_only_as_many_spans_fold_as_the_overshoot_needs_oldest_first():
    conv = live(_two_quests())
    alts = orr._alternates[CID]
    assert len(alts) == 2
    s0 = len(alts[0][0]) - len(alts[0][1])
    out = orr.recover(CID, conv, 3, refusal(need_tokens_for(s0 - 50)), server_turn=False)
    t = texts(conv)
    assert "tributary tb-" in t[0] and "first answer" in t[0]
    assert "tributary" not in t[1] and "bg line 007" in t[1]
    assert len(out["steps"][0]["items"]) == 1 and len(orr._alternates[CID]) == 1
    # A later refusal in the same turn takes the next one.
    out = orr.recover(CID, conv, 9, refusal(need_tokens_for(s0 - 50)), server_turn=False)
    assert "tributary tb-" in texts(conv)[1] and out["attempt"] == 2


def test_a_span_another_result_points_at_is_not_offered():
    body = _big("shared", 60)
    early = "Reading.\n\n" + _read("x.py", body) + "\n\nSummary of x."
    later = ("Checking.\n\n" + _read("x.py", body) + "\n\nSame file; also:\n\n"
             + _shell("wc -l x.py", "60 x.py") + "\n\n" + FINAL)
    conv = live([H(), A(early), H(), A(later), H(), A("a"), H(), A("b")])
    assert "elided on replay" in texts(conv)[0]            # the early copy points at the later
    assert orr._alternates[CID] == []
    # Control: without the early read the same span is offered.
    conv = live([H(), A(later), H(), A("a"), H(), A("b")])
    assert len(orr._alternates[CID]) == 1


def test_signed_thinking_after_the_folded_message_is_removed():
    conv = live(_two_quests())
    tool_round(conv, "small")
    assert orr.recover(CID, conv, 2, refusal(1010), server_turn=False)
    reply = conv[-2]["content"]
    assert [b["type"] for b in reply] == ["tool_use"]


def test_each_recovery_is_recorded_for_the_turn_and_reset_by_the_next():
    conv = live(_two_quests())
    assert orr.attempt_history(CID) == []
    orr.recover(CID, conv, 3, refusal(1010), server_turn=False)
    tool_round(conv, "r" * 50_000)
    orr.recover(CID, conv, 5, refusal(1010), server_turn=False)
    hist = orr.attempt_history(CID)
    assert [(a["iteration"], a["tokens"], a["outcome"]) for a in hist] == [(3, 1010, "refused"), (5, 1010, "refused")]
    assert hist[0]["recovery"] == "fold" and hist[1]["recovery"] in ("fold", "fold+shed_results", "shed_results")
    live([H("q0"), A("a0")])                               # the next turn
    assert orr.attempt_history(CID) == []
    assert orr.attempt_history(None) == [] and orr.attempt_history("nope") == []


# ── shed ──────────────────────────────────────────────────────────────────

def test_a_persons_turn_with_nothing_to_fold_sheds_and_is_told_how_to_go_on():
    conv = live([H("q0"), A("a0")])
    tool_round(conv, "r" * 50_000)
    out = orr.recover(CID, conv, 4, refusal(1010), server_turn=False)
    assert [s["kind"] for s in out["steps"]] == ["shed_results"]
    blocks = conv[-1]["content"]
    assert "50,000 characters" in blocks[0]["content"] and "r" * 100 not in str(conv)
    assert "smaller piece" in blocks[-1]["text"]
    assert "removed this turn's 1 newest tool result" in out["line"]


def test_a_server_started_turn_is_left_to_the_handoff_unless_folding_is_enough():
    conv = live([H("q0"), A("a0")])
    tool_round(conv, "r" * 50_000)
    before = copy.deepcopy(conv)
    assert orr.recover(CID, conv, 4, refusal(1010), server_turn=True) is None
    assert conv == before
    # Folding alone is enough: lossless, so it is done for a server turn too.
    conv = live(_two_quests())
    out = orr.recover(CID, conv, 4, refusal(1010), server_turn=True)
    assert [s["kind"] for s in out["steps"]] == ["fold"]


def test_nothing_is_changed_when_room_cannot_be_made():
    conv = live(_two_quests())
    tool_round(conv, "tiny")
    before = copy.deepcopy(conv)
    for kw, it in (({"server_turn": False}, 3),                        # 5,000 tokens over
                   ({"server_turn": False, "background": True}, 3)):
        assert orr.recover(CID, conv, it, refusal(6000), **kw) is None
        assert conv == before
    # A conversation whose history was never prepared this turn is not touched.
    assert orr.recover("unknown", conv, 3, refusal(1010), server_turn=False) is None
    assert conv == before
    assert orr.recover(CID, conv, 3, refusal(1010), server_turn=False)   # control
    # At a turn's start there is nothing to shed (live() prepares a new turn).
    start = live([H("q0"), A("a0")])
    assert orr.recover(CID, start, 0, refusal(1010), server_turn=False) is None


def test_recoveries_are_capped_per_turn_and_reset_by_the_next_turn(monkeypatch):
    monkeypatch.setenv("ZIYA_OVERFLOW_RECOVERY", "0")
    conv = live([H("q0"), A("a0")])
    tool_round(conv, "r" * 50_000)
    assert orr.recover(CID, conv, 1, refusal(1010), server_turn=False) is None   # switched off
    monkeypatch.delenv("ZIYA_OVERFLOW_RECOVERY")
    for i in range(orr.MAX_PER_TURN):
        tool_round(conv, "r" * 50_000)
        assert orr.recover(CID, conv, i + 1, refusal(1010), server_turn=False)
    tool_round(conv, "r" * 50_000)
    assert orr.recover(CID, conv, 9, refusal(1010), server_turn=False) is None
    conv = live([H("q0"), A("a0")])                 # the next turn's history is prepared
    tool_round(conv, "r" * 50_000)
    assert orr.recover(CID, conv, 1, refusal(1010), server_turn=False)


def test_a_background_turn_does_not_replace_the_stash():
    live(_two_quests())
    rewrite_tool_history([H(), A("x")], fold=GATED, conversation_id=CID, record_savings=False)
    assert len(orr._alternates[CID]) == 2


# ── the executor calls it ─────────────────────────────────────────────────

def test_the_executor_tries_recovery_before_the_handoff_path_and_resends():
    """Fails until the executor diff is applied."""
    from app.streaming_tool_executor import StreamingToolExecutor
    src = inspect.getsource(StreamingToolExecutor._stream_with_tools_impl)
    call = src.index("overflow_resend.recover_async(")
    assert "conversation_id, conversation, iteration" in src[call:call + 200]
    assert call < src.index("auto_handoff.on_rejection(")
    assert "ErrorType.CONTEXT_LIMIT" in src[call - 500:call]
    after = src[call:src.index("auto_handoff.on_rejection(", call)]
    assert "_recovered['line']" in after and "thinking_signature_retry_pending = True" in after
    assert "break" in after
