"""Turn-end gate for research rigor (app/utils/research_gate.py).

The reported failure: an answer that says what it inferred and which
avenues it did not pursue.  The gate returns such a draft to the model with
the open items listed, at deep and exhaustive rigor, and does nothing at
all at standard.
"""
import json
from types import SimpleNamespace

import pytest

from app.utils import research_gate as rg
from app.utils.research_mode import DEFAULT_MODE, QUICK_DISCLAIMER, resolve

DEEP = resolve({"rigor": "deep"})
EXHAUSTIVE = resolve({"rigor": "exhaustive"})
QUICK = resolve({"rigor": "quick"})

DRAFT = ("The lease expiry explains two of the three failures. The third is likely "
         "a relay timeout; I did not check the relay logs.")
CLOSABLE = {"text": "third failure is likely a relay timeout", "kind": "inferred",
            "closable": True, "reason": "", "material": True}
UNPURSUED = {"text": "relay logs not checked", "kind": "unpursued",
             "closable": True, "reason": "", "material": False}
BLOCKED = {"text": "production DB row count", "kind": "unpursued", "closable": False,
           "reason": "no credentials for prod", "material": True}


def _reply(*items):
    return json.dumps({"open_items": list(items)})


@pytest.fixture
def judge(monkeypatch):
    """Scripted judge replies; records the calls."""
    calls = []
    script = []

    async def fake(category, system_prompt, user_message, max_tokens=0, temperature=0.0):
        calls.append({"category": category, "user": user_message})
        step = script.pop(0) if script else _reply()
        if isinstance(step, BaseException):
            raise step
        return step

    monkeypatch.setattr("app.services.model_resolver.call_service_model", fake)
    monkeypatch.setattr(rg, "parked_beads", lambda cid: [])
    return SimpleNamespace(calls=calls, script=script)


async def _end(mode, state=None, *, reason="stream_end", answer=DRAFT, iteration=3):
    return await rg.at_turn_end(
        mode, state or rg.GateState(), reason=reason, answer=answer,
        messages=[{"role": "user", "content": "why did the three jobs fail"}],
        conversation_id="c1", iteration=iteration, max_iterations=200)


# ── standard and no mode: nothing happens ─────────────────────────────────

@pytest.mark.parametrize("mode", [None, DEFAULT_MODE, resolve({"evidence": "strict"})])
async def test_standard_rigor_ends_without_asking_the_judge(judge, mode):
    judge.script.append(_reply(CLOSABLE))
    out = await _end(mode)
    assert (out.action, out.note, out.notice) == ("end", None, None)
    assert judge.calls == []


async def test_the_same_draft_continues_at_deep_and_exhaustive(judge):
    for mode in (DEEP, EXHAUSTIVE):
        judge.script.append(_reply(CLOSABLE, UNPURSUED))
        out = await _end(mode)
        assert out.action == "continue"
        assert "third failure is likely a relay timeout" in out.note
        assert "relay logs not checked" in out.note      # deep keeps non-material items too
        assert f"rigor {mode.rigor}" in out.note
        assert "2 open items" in out.notice
    assert [c["category"] for c in judge.calls] == [rg.JUDGE_CATEGORY] * 2
    assert DRAFT in judge.calls[0]["user"] and "three jobs fail" in judge.calls[0]["user"]


async def test_quick_ends_with_the_harness_disclaimer_and_no_judge(judge):
    out = await _end(QUICK)
    assert (out.action, out.notice) == ("end", QUICK_DISCLAIMER)
    assert judge.calls == []


# ── what may end a deep turn ──────────────────────────────────────────────

async def test_blocked_items_alone_end_the_turn(judge):
    judge.script.append(_reply(BLOCKED))
    out = await _end(DEEP)
    assert out.action == "end" and out.notice is None
    assert [i.reason for i in out.blocked] == ["no credentials for prod"]


async def test_no_open_items_ends_the_turn_silently(judge):
    out = await _end(DEEP)
    assert (out.action, out.notice) == ("end", None)
    assert len(judge.calls) == 1          # positive control: the judge was asked


@pytest.mark.parametrize("reason", ["runaway_loop", "repetition_stopped", "refusal",
                                    "max_iterations", "oversized_output"])
async def test_a_turn_cut_short_is_not_audited(judge, reason):
    judge.script.append(_reply(CLOSABLE))
    assert (await _end(DEEP, reason=reason)).action == "end"
    assert judge.calls == []


@pytest.mark.parametrize("reason", sorted(rg.GATE_END_REASONS))
async def test_every_clean_end_reason_is_audited(judge, reason):
    judge.script.append(_reply(CLOSABLE))
    assert (await _end(DEEP, reason=reason)).action == "continue"


def test_clean_end_reasons_are_ones_the_decider_returns():
    import inspect
    from app.streaming_tool_executor import StreamingToolExecutor
    src = inspect.getsource(StreamingToolExecutor._decide_no_tool_outcome)
    for reason in rg.GATE_END_REASONS:
        assert f"('end', '{reason}'" in src, reason


# ── bounds ────────────────────────────────────────────────────────────────

async def test_deep_stops_after_its_round_cap_and_says_what_is_open(judge):
    state = rg.GateState()
    cap = rg.POLICIES["deep"].max_rounds
    for n in range(cap):
        judge.script.append(_reply(CLOSABLE))
        assert (await _end(DEEP, state, iteration=3 + 5 * n)).action == "continue"
    judge.script.append(_reply(CLOSABLE))
    out = await _end(DEEP, state, iteration=3 + 5 * cap)
    assert out.action == "end"
    assert f"stopped after {cap} rounds" in out.notice
    assert "third failure is likely a relay timeout" in out.notice


async def test_exhaustive_has_no_round_cap(judge):
    state = rg.GateState()
    for n in range(rg.POLICIES["deep"].max_rounds + 6):
        judge.script.append(_reply(CLOSABLE))
        assert (await _end(EXHAUSTIVE, state, iteration=3 + 5 * n)).action == "continue"


async def test_a_draft_returned_without_tool_work_stalls_out(judge):
    """Consecutive iterations mean no tool ran in between."""
    state = rg.GateState()
    cap = rg.POLICIES["exhaustive"].stall_cap
    judge.script.append(_reply(CLOSABLE))
    assert (await _end(EXHAUSTIVE, state, iteration=3)).action == "continue"
    for n in range(1, cap):
        judge.script.append(_reply(CLOSABLE))
        assert (await _end(EXHAUSTIVE, state, iteration=3 + n)).action == "continue"
    judge.script.append(_reply(CLOSABLE))
    out = await _end(EXHAUSTIVE, state, iteration=3 + cap)
    assert out.action == "end" and "without further investigation" in out.notice


async def test_tool_work_between_rounds_resets_the_stall_count(judge):
    state = rg.GateState()
    for iteration in (3, 4, 9, 10, 15, 16):
        judge.script.append(_reply(CLOSABLE))
        assert (await _end(EXHAUSTIVE, state, iteration=iteration)).action == "continue"


async def test_no_continue_on_the_last_iteration(judge):
    judge.script.append(_reply(CLOSABLE))
    out = await rg.at_turn_end(DEEP, rg.GateState(), reason="stream_end", answer=DRAFT,
                               messages=[], conversation_id="c1", iteration=199,
                               max_iterations=200)
    assert out.action == "end" and "iteration limit" in out.notice


# ── judge failure is visible ──────────────────────────────────────────────

async def test_judge_is_retried_once_then_the_turn_ends_with_a_notice(judge):
    from app.utils.infra_errors import ServiceInfraError
    judge.script.extend([ServiceInfraError(RuntimeError("expired"), where="t"), "not json"])
    out = await _end(DEEP)
    assert out.action == "end" and "did not run" in out.notice
    assert len(judge.calls) == 2


async def test_a_failed_first_call_followed_by_a_good_one_is_used(judge):
    judge.script.extend([RuntimeError("blip"), _reply(CLOSABLE)])
    assert (await _end(DEEP)).action == "continue"


# ── parked beads ──────────────────────────────────────────────────────────

async def test_parked_beads_hold_a_deep_turn_open_once_each(judge, monkeypatch):
    bead = SimpleNamespace(id="bead_1", content="check retry backoff", status="parked")
    monkeypatch.setattr(rg, "parked_beads", lambda cid: [bead])
    state = rg.GateState()
    first = await _end(DEEP, state, iteration=3)
    assert first.action == "continue" and "check retry backoff" in first.note
    assert "thread you noted and set aside" in first.note
    # Still parked on the next pass: it was presented, so it no longer holds the turn.
    assert (await _end(DEEP, state, iteration=9)).action == "end"


def test_parked_beads_reads_the_conversations_tree(monkeypatch):
    tree = SimpleNamespace(parked_beads=[SimpleNamespace(id="b", content="x")])
    seen = {}

    def fake_load(chat_storage=None, conversation_id=None):
        seen["cid"] = conversation_id
        return tree
    monkeypatch.setattr("app.storage.beads.load_bead_tree", fake_load)
    assert rg.parked_beads("c9") == tree.parked_beads and seen["cid"] == "c9"
    assert rg.parked_beads(None) == []


# ── pure pieces ───────────────────────────────────────────────────────────

def test_material_policy_keeps_only_material_closable_items():
    policy = rg.GatePolicy(keep="material", max_rounds=1, beads=False)
    items = rg.parse_open_items(_reply(CLOSABLE, UNPURSUED, BLOCKED))
    out = rg.decide(policy, items, rg.GateState(), rigor="standard", iteration=2, max_iterations=200)
    assert out.action == "continue"
    assert [i.text for i in out.kept] == [CLOSABLE["text"]]
    only_minor = rg.parse_open_items(_reply(UNPURSUED))
    assert rg.decide(policy, only_minor, rg.GateState(), rigor="standard",
                     iteration=2, max_iterations=200).action == "end"


def test_standard_has_no_gate_policy():
    assert "standard" not in rg.POLICIES and "quick" not in rg.POLICIES


@pytest.mark.parametrize("reply,expected", [
    (None, None), ("", None), ("no items found", None), ('{"items": []}', None),
    ('{"open_items": "none"}', None), ('{"open_items": []}', []),
])
def test_parse_rejects_what_is_not_the_asked_for_json(reply, expected):
    assert rg.parse_open_items(reply) == expected


def test_parse_tolerates_a_fence_and_reads_missing_flags_as_strict():
    reply = "```json\n" + json.dumps({"open_items": [
        {"text": "a"}, {"text": ""}, "junk", {"text": "b", "closable": False, "reason": "needs VPN"},
    ]}) + "\n```"
    items = rg.parse_open_items(reply)
    assert [(i.text, i.closable, i.material) for i in items] == [("a", True, True), ("b", False, True)]
    assert items[1].reason == "needs VPN"


def test_question_from_reads_dicts_objects_and_block_content():
    assert rg.question_from([{"role": "user", "content": "q1"},
                             {"role": "assistant", "content": "a"}]) == "q1"
    human = SimpleNamespace(type="human", content=[{"type": "text", "text": "q2"},
                                                   {"type": "image", "source": {}}])
    assert rg.question_from([SimpleNamespace(type="system", content="s"), human]) == "q2"
    assert rg.question_from([]) == "" and rg.question_from(None) == ""


def test_judge_is_told_ownership_is_not_a_blocker():
    flat = " ".join(rg._SYSTEM_PROMPT.split())
    assert "Ownership is never a reason" in flat
    assert "outside the user's role or responsibility" in flat


def test_judge_does_not_bounce_a_draft_for_waiting_on_its_children():
    flat = " ".join(rg._SYSTEM_PROMPT.split())
    assert "handed to child conversations" in flat and "waiting for" in flat


# ── a deep parent's child ─────────────────────────────────────────────────

async def test_a_deep_child_is_gated_inside_its_avenue_and_beads_are_left_to_the_parent(judge, monkeypatch):
    from app.utils.research_mode import mode_for_record
    child = mode_for_record({"researchContext": {"parentRigor": "deep"}}, None, None)
    assert child.rigor == "standard"                       # ... and is gated all the same
    monkeypatch.setattr(rg, "parked_beads", lambda cid: [SimpleNamespace(id="b", content="x")])
    judge.script.append(_reply(CLOSABLE))
    out = await _end(child)
    assert out.action == "continue" and "deep, assigned avenue" in out.note
    assert "x" not in [i.text for i in out.kept]           # no bead item
    assert judge.calls[0]["user"].startswith("NOTE: this draft is a report on ONE assigned avenue")
    # Control: a parent's judge call carries no such note.
    judge.script.append(_reply())
    await _end(DEEP)
    assert judge.calls[1]["user"].startswith("USER QUESTION:")
    # With nothing open in its avenue, the child ends; beads do not hold it.
    assert (await _end(child)).action == "end"
