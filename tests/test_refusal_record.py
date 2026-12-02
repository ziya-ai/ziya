"""The refusal record (app/utils/refusal_details.py, design/refusal-diagnostics.md).

A provider refusal used to reach the user as one sentence naming the
category.  Reported 2026-12-01: fable-5-2 on Bedrock was stopped with
category ``cyber`` ten seconds into its reasoning, and the user saw a
collapsed "Warning Details" block, "(Partial response preserved - 24
characters)" (the 24 characters were a thinking marker) and the same sentence
again in a second message.

These cover the record itself, which is pure.  The loop that builds it and
the frame that carries it are in tests/test_refusal_record_seam.py.
"""
import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from app.utils import overflow_collect as oc
from app.utils import refusal_details as rd

EXPL = ("This request triggered restrictions on violative cyber content and was "
        "blocked under Anthropic's Usage Policy. To learn more, see "
        "https://platform.claude.com/docs/en/build-with-claude/refusals-and-fallback.")


def usage(output=120):
    return SimpleNamespace(input_tokens=2105, output_tokens=output,
                           cache_read_tokens=0, cache_write_tokens=583193)


def ids(record):
    return [a["id"] for a in record["actions"]]


# ── the reported case ─────────────────────────────────────────────────────

def test_the_reported_refusal_says_where_it_landed_and_what_it_cost():
    system = "PROMPT\n\n" + rd.CODEBASE_MARKER + "\n\nFile: a.py\n" + "x" * 1000
    r = rd.refusal_record(
        category="cyber", explanation=EXPL, iteration=0, thinking_seen=True,
        usage=usage(), elapsed_s=141.2, streamed_s=10.2, model="us.anthropic.claude-fable-5-2",
        provider="bedrock", request_id="req-123", system_content=system,
        conversation=[{"role": "user", "content": "monetize the compute"}], tool_count=143)
    assert (r["phase"], r["iteration"], r["category"]) == ("reasoning", 0, "cyber")
    assert r["headline"] == "Stopped by the provider's safety classifier"
    assert r["when"] == ("The response was stopped 10 s in, while the model was reasoning; "
                         "no answer text was produced.")
    assert (r["elapsedSeconds"], r["streamedSeconds"]) == (141.2, 10.2)
    assert r["streamed"] == {"thinking": True, "textChars": 0, "toolCalls": 0}
    # Not a size-dependent category: nothing was retried, and it says so.
    assert (r["recoverable"], r["retry"]) == (False, "not_retried_category")
    assert r["tokens"] == {"input": 2105, "cacheRead": 0, "cacheWrite": 583193, "output": 120}
    assert r["billing"] == "partial" and "output already streamed" in r["billingText"]
    assert r["meaning"].startswith("The request could enable cyber harm")
    assert "Benign security work" in r["note"]
    assert (r["model"], r["provider"], r["requestId"]) == (
        "us.anthropic.claude-fable-5-2", "bedrock", "req-123")
    files = len("\n\nFile: a.py\n") + 1000              # everything after the marker
    assert r["sent"] == {"systemChars": len(system), "fileContextChars": files,
                         "conversationChars": 20, "messages": 1, "tools": 143}
    assert r["newInRequest"] == {"basis": "first_request", "count": 0, "items": []}
    assert ids(r) == ["rephrase", "switch_model", "mute_exchange", "report"]
    for part in ("category: cyber", "10 s in", EXPL, "Ziya did not retry", "Options:"):
        assert part in r["summary"]
    json.dumps(r)                                        # it goes over the wire


# ── phase and billing ─────────────────────────────────────────────────────

@pytest.mark.parametrize("kw, phase", [
    ({}, "before_output"),
    ({"thinking_seen": True}, "reasoning"),
    ({"output_tokens": 40}, "reasoning"),               # reasoning generated, not streamed
    ({"thinking_seen": True, "text_chars": 12}, "answer"),
    ({"text_chars": 12, "tool_calls": 1}, "tool_call"),
    ({"tool_calls": 2}, "tool_call"),
])
def test_phase_rows(kw, phase):
    assert rd.phase_of(**kw) == phase


@pytest.mark.parametrize("category, phase, billing", [
    ("cyber", "before_output", "none"),
    ("general_harms", "before_output", "none"),
    (None, "before_output", "none"),
    ("bio", "before_output", "full"),
    ("frontier_llm", "before_output", "full"),
    ("reasoning_extraction", "before_output", "full"),
    ("cyber", "reasoning", "partial"),
    ("bio", "answer", "partial"),
    (None, "tool_call", "partial"),
])
def test_billing_rows(category, phase, billing):
    assert rd.billing_of(category, phase) == billing


def test_wording_follows_the_phase():
    before = rd.refusal_record(category="cyber")
    assert before["headline"] == "Declined by the provider's safety classifier"
    assert before["when"] == "The request was declined before any output."
    assert before["streamedSeconds"] is None and before["billing"] == "none"
    answer = rd.refusal_record(category="cyber", text_chars=1234, streamed_s=75)
    assert "1 min 15 s in, after 1,234 characters of the answer" in answer["when"]
    assert "incomplete" in answer["when"]
    tool = rd.refusal_record(category="cyber", text_chars=9, tool_calls=1, streamed_s=0.4)
    assert "under a second in, while the model was writing a tool call" in tool["when"]
    assert "was not run" in tool["when"]
    # No timing known: the sentence does not invent one.
    assert rd.refusal_record(category="cyber", thinking_seen=True)["when"].startswith(
        "The response was stopped while the model was reasoning")
    # No category: not called a classifier.
    assert rd.refusal_record()["headline"] == "Declined by the model provider"
    assert "category: not given" in rd.refusal_record()["summary"]


# ── what was new in the request ───────────────────────────────────────────

BIG, SMALL = "r" * 5000, "s" * 40

ANTHROPIC = [
    {"role": "user", "content": "go"},
    {"role": "assistant", "content": [
        {"type": "tool_use", "id": "t1", "name": "mcp_fetch", "input": {}},
        {"type": "tool_use", "id": "t2", "name": "file_read", "input": {}}]},
    {"role": "user", "content": [
        {"type": "tool_result", "tool_use_id": "t2", "content": SMALL},
        {"type": "tool_result", "tool_use_id": "t1", "content": [{"type": "text", "text": BIG}]},
        {"type": "text", "text": "[System: a notice]"}]},
]
OPENAI = [
    {"role": "user", "content": "go"},
    {"role": "assistant", "content": None, "tool_calls": [
        {"id": "c1", "function": {"name": "mcp_fetch"}}]},
    {"role": "tool", "tool_call_id": "c1", "content": BIG},
]
CONVERSE = [
    {"role": "user", "content": [{"text": "go"}]},
    {"role": "assistant", "content": [{"toolUse": {"toolUseId": "c1", "name": "mcp_fetch"}}]},
    {"role": "user", "content": [{"toolResult": {"toolUseId": "c1", "content": [{"text": BIG}]}}]},
]


def test_after_a_tool_round_the_new_content_is_that_rounds_results():
    new = rd.new_in_request(ANTHROPIC)
    assert new == {"basis": "previous_request", "count": 2, "items": [
        {"kind": "tool_result", "tool": "mcp_fetch", "chars": 5000},
        {"kind": "tool_result", "tool": "file_read", "chars": 40}]}
    for conv in (OPENAI, CONVERSE):
        assert rd.new_in_request(conv)["items"] == [
            {"kind": "tool_result", "tool": "mcp_fetch", "chars": 5000}]
    # Only the results after the LAST response count: an earlier round's do not.
    later = ANTHROPIC + [{"role": "assistant", "content": "done"},
                         {"role": "user", "content": "and now this"}]
    assert rd.new_in_request(later) == {
        "basis": "previous_response", "count": 1, "items": [{"kind": "user_message"}]}
    assert rd.new_in_request([{"role": "user", "content": "hi"}])["basis"] == "first_request"
    assert rd.new_in_request(None)["basis"] == "first_request"


def test_many_results_are_counted_and_the_largest_listed():
    calls = [{"type": "tool_use", "id": f"t{i}", "name": f"tool{i}", "input": {}} for i in range(7)]
    results = [{"type": "tool_result", "tool_use_id": f"t{i}", "content": "x" * (i + 1)}
               for i in range(7)]
    new = rd.new_in_request([{"role": "assistant", "content": calls},
                             {"role": "user", "content": results}])
    assert new["count"] == 7
    assert [i["tool"] for i in new["items"]] == ["tool6", "tool5", "tool4", "tool3"]


def test_a_refusal_after_tool_results_leads_with_muting_the_turn():
    r = rd.refusal_record(category="cyber", iteration=3, conversation=ANTHROPIC)
    assert ids(r)[0] == "mute_exchange" and "tool output this turn added" in r["actions"][0]["text"]
    assert r["newInRequest"]["basis"] == "previous_request"


# ── retry state and actions ───────────────────────────────────────────────

def test_retry_states():
    assert rd.refusal_record(category="cyber")["retry"] == "not_retried_category"
    started = rd.refusal_record(category="reasoning_extraction", text_chars=50)
    assert started["retry"] == "not_retried_started"
    assert "the response had already started" in started["summary"]
    once = rd.refusal_record(category="reasoning_extraction", retries=1)
    assert (once["retry"], once["retries"]) == ("retried", 1)
    assert "retried once with reduced context" in once["summary"]
    assert "retried 2 times" in rd.refusal_record(retries=2)["summary"]
    nothing = rd.refusal_record(category=None, retries=0)
    assert nothing["retry"] == "nothing_to_reduce" and nothing["recoverable"] is True


def test_actions_follow_the_category():
    extraction = rd.refusal_record(category="reasoning_extraction")
    # The provider names no fallback model for this one: change the prompt.
    assert ids(extraction) == ["keep_reasoning_in_thinking", "reduce_context", "report"]
    assert "write out its reasoning" in extraction["summary"]
    unnamed = rd.refusal_record(category=None)
    assert ids(unnamed) == ["reduce_context", "rephrase", "switch_model", "mute_exchange", "report"]
    assert "remove or mute large recent messages" in unnamed["summary"]
    named = rd.refusal_record(category="bio")
    assert "reduce_context" not in ids(named)
    assert named["actions"][-1]["text"].endswith("report it to the provider.")
    with_id = rd.refusal_record(category="bio", request_id="abc")
    assert with_id["actions"][-1]["text"].endswith("with the request ID.")


def test_a_category_ziya_does_not_know_is_named_and_not_explained():
    r = rd.refusal_record(category="some_future_category", explanation="New rule.")
    assert (r["meaning"], r["note"]) == (None, None)
    assert "category: some_future_category" in r["summary"] and "New rule." in r["summary"]
    assert r["recoverable"] is False


# ── robustness ────────────────────────────────────────────────────────────

def test_mock_and_junk_inputs_never_reach_the_text():
    r = rd.refusal_record(category=MagicMock(), explanation=MagicMock(), usage=MagicMock(),
                          model=MagicMock(), provider=MagicMock(), request_id=MagicMock(),
                          thinking_seen=MagicMock(), elapsed_s=MagicMock(), streamed_s="soon",
                          tool_count=MagicMock(), text_chars=None, system_content=object())
    assert r["phase"] == "before_output" and r["category"] is None
    assert r["tokens"] == {"input": 0, "cacheRead": 0, "cacheWrite": 0, "output": 0}
    assert (r["model"], r["provider"], r["requestId"], r["elapsedSeconds"]) == (None,) * 4
    assert "Mock" not in json.dumps(r)
    # Usage as a dict works too.
    assert rd.refusal_record(usage={"input_tokens": 7})["tokens"]["input"] == 7


def test_the_chunk_is_tagged_and_survives_a_record_that_cannot_be_built():
    chunk = rd.refusal_chunk(category="cyber", explanation="Blocked.", thinking_seen=True)
    assert (chunk["type"], chunk["error"], chunk["error_type"], chunk["can_retry"]) == (
        "error", "refusal", "refusal", False)
    assert chunk["content"] == chunk["refusal"]["summary"]
    # A conversation that cannot be walked: the error is still reported.
    broken = rd.refusal_chunk(category="cyber", explanation="Blocked.", conversation=5)
    assert "refusal" not in broken and broken["error"] == "refusal"
    assert "cyber" in broken["content"] and "Blocked." in broken["content"]


def test_the_server_relays_the_record_beside_a_recovery_record():
    chunk = rd.refusal_chunk(category="cyber")
    assert oc.relay_fields(chunk) == {"refusal": chunk["refusal"]}
    both = {**chunk, "recovery": {"outcome": "card"}}
    assert set(oc.relay_fields(both)) == {"recovery", "refusal"}
    assert oc.relay_fields({"type": "error", "content": "x"}) == {}
    assert rd.relay_fields(None) == {} and rd.relay_fields({"refusal": "text"}) == {}


# Substrings the client's showError (frontend/src/apis/chatApi.ts) uses to
# pick the auth, context-size and connection banners.
BANNER_TRIGGERS = ("too large", "too long", "tokens >", "prompt is too", "credential",
                   "mwinit", "Could not connect", "Connection aborted", "Connection broken",
                   "ValidationException", "ExpiredToken")


@pytest.mark.parametrize("category", [None, *rd.CATEGORY_INFO, "some_future_category"])
def test_ziyas_own_wording_cannot_select_another_banner(category):
    for kw in ({}, {"thinking_seen": True, "streamed_s": 3}, {"text_chars": 80},
               {"tool_calls": 1}, {"retries": 2}, {"conversation": ANTHROPIC}):
        r = rd.refusal_record(category=category, **kw)
        texts = [r["summary"], r["when"], r["retryText"], r["billingText"],
                 *(a["text"] for a in r["actions"]), r["meaning"] or "", r["note"] or ""]
        for text in texts:
            assert not [t for t in BANNER_TRIGGERS if t in text], text


# ── the records the frontend's tests render ───────────────────────────────

FIXTURE = (Path(__file__).resolve().parents[1]
           / "frontend/src/utils/__tests__/refusalRecordFixture.json")


def fixture_records():
    system = "PROMPT\n\n" + rd.CODEBASE_MARKER + "\n\nFile: a.py\n" + "x" * 1000
    return {
        # The reported case: stopped while reasoning, at the turn's first request.
        "reasoning": rd.refusal_record(
            category="cyber", explanation=EXPL, iteration=0, thinking_seen=True,
            usage=usage(), elapsed_s=141.2, streamed_s=10.2,
            model="us.anthropic.claude-fable-5-2", provider="bedrock", request_id="req-123",
            system_content=system,
            conversation=[{"role": "user", "content": "monetize the compute"}], tool_count=143),
        # Declined before any output, after three tool rounds.
        "afterTools": rd.refusal_record(
            category="cyber", explanation="Blocked.", iteration=3, usage=usage(0),
            elapsed_s=4.0, model="m", provider="bedrock", system_content=system,
            conversation=ANTHROPIC, tool_count=12),
        # Stopped after answer text had streamed.
        "midAnswer": rd.refusal_record(
            category="general_harms", explanation="Stopped.", iteration=0, thinking_seen=True,
            text_chars=1234, usage=usage(400), elapsed_s=30, streamed_s=12, model="m",
            system_content=system, conversation=[{"role": "user", "content": "q"}]),
        # No category, the ladder retried twice.
        "ladder": rd.refusal_record(
            category=None, iteration=1, usage=usage(0), retries=2, model="m",
            system_content=system, conversation=ANTHROPIC),
    }


def test_the_frontend_fixture_is_what_the_server_builds():
    """frontend/src/**/__tests__/refusal*.test.* render this file, so the
    card is tested against records the server really produces.  After a
    change to the record: ``python3 -m tests.test_refusal_record``."""
    assert json.loads(FIXTURE.read_text()) == fixture_records()


if __name__ == "__main__":
    FIXTURE.write_text(json.dumps(fixture_records(), indent=1) + "\n")
    print(f"wrote {FIXTURE}")
