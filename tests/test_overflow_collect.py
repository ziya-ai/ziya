"""The collector that fills the recovery planner's inputs from a refused
turn (app/utils/overflow_collect.py).

Seam: the executor's live message list + the chat record + the stash the
history rewrite left -> ``collect`` -> ``plan``.  The message list is built
the way the executor holds it; files are real files on disk.
"""
import pytest

from app.utils import handoff_prelude as hp
from app.utils import overflow_collect as oc
from app.utils import overflow_resend as orr
from app.utils import tool_history_rewrite as thr
from app.utils.tool_history_rewrite import rewrite_tool_history

from tests.test_tributary_fold import A, GATED, H, _quest

CID = "conv-overflow-collect"
REFUSED = "prompt is too long: 100000 tokens > 90000 maximum"


@pytest.fixture(autouse=True)
def _clean(monkeypatch):
    monkeypatch.setattr(orr, "_chars_per_token", lambda tokens, chars: 4.0)
    orr._reset_for_tests()
    hp.clear_pressure_cache()
    thr.clear_fold_savings()
    yield
    orr._reset_for_tests()
    hp.clear_pressure_cache()


def live():
    """History (one foldable hunt), then a turn in progress: a question, a
    reply with two calls, their results, and a harness notice."""
    hist = [H("first question"), A(_quest()), H("second"), A("a1"), H("third"), A("a2")]
    out = rewrite_tool_history(hist, elide_redundant=True, fold=GATED, conversation_id=CID)
    conv = [{"role": "user" if m["type"] == "human" else "assistant", "content": m["content"]}
            for m in out]
    conv.append({"role": "user", "content": [{"type": "text", "text": "now   do the big\nthing"}]})
    conv.append({"role": "assistant", "content": [
        {"type": "tool_use", "id": "t1", "name": "mcp_run_shell_command", "input": {}},
        {"type": "tool_use", "id": "t2", "name": "file_read", "input": {}}]})
    conv.append({"role": "user", "content": [
        {"type": "tool_result", "tool_use_id": "t1", "content": "r" * 40_000},
        {"type": "tool_result", "tool_use_id": "t2", "content": "s" * 8_000},
        {"type": "text", "text": "[System: a notice]"}]})
    return conv


def test_turns_tool_output_fold_and_shed_are_measured_from_the_live_list():
    conv = live()
    inp = oc.collect(CID, conv, "S" * 4000, 3, REFUSED, record={}, selection=[], server_turn=False)
    assert (inp.limit, inp.sent_tokens, inp.iteration, inp.turn_started_by) == (90_000, 100_000, 3, "person")
    # Four turns; the tool-result message and its notice start none.
    assert [(t.turn, t.current, t.protected) for t in inp.turns] == [
        (1, False, False), (2, False, False), (3, False, False), (4, True, False)]
    assert inp.turns[3].preview == "now do the big thing"
    assert inp.turns[3].tokens < 100                       # the message alone
    assert inp.turns[0].tokens > inp.turns[1].tokens       # the hunt is in turn 1
    assert inp.tool_output_this_turn == 12_000             # 48,000 chars / 4
    assert inp.tool_output_earlier > 500                   # the hunt's result envelopes
    assert (inp.shed_count, inp.shed_tokens) == (2, 12_000)
    assert inp.fold_count == 1 and inp.fold_saving_tokens > 500
    assert inp.largest_tool_results == (("mcp_run_shell_command", 10_000), ("file_read", 2_000))
    assert inp.overhead_tokens == 1_000 and inp.files == ()
    # Nothing was changed.
    assert conv == live()


def test_the_record_supplies_files_owners_touches_draft_and_the_assignment(tmp_path):
    (tmp_path / "mine.py").write_text("x = 1\n" * 400)
    (tmp_path / "written.py").write_text("y = 2\n" * 200)
    (tmp_path / "picked.py").write_text("z = 3\n" * 100)
    record = {"additionalFiles": ["mine.py", "written.py", "gone.py"],
              "_autoAddedFiles": ["written.py"], "_fileTouches": {"mine.py": 7},
              "spawnedBy": "parent-id",
              "handoffDraft": {"document": "## State\n" + "d" * 391}}
    inp = oc.collect(CID, live(), "", 1, REFUSED, record=record, selection=["picked.py", "mine.py"],
                     project_root=str(tmp_path), server_turn=True)
    assert [(f.path, f.owner, f.last_touch) for f in inp.files] == [
        ("mine.py", None, 7), ("written.py", "auto", None), ("picked.py", None, None)]
    assert all(f.tokens > 0 for f in inp.files)
    assert inp.files[0].tokens > inp.files[1].tokens > inp.files[2].tokens
    assert inp.turn_started_by == "server"
    assert inp.turns[0].protected and not inp.turns[1].protected
    assert (inp.has_draft, inp.handoff_document_tokens) == (True, 100)


def test_a_refusal_whose_size_is_unknown_yields_nothing_and_a_recorded_limit_is_used():
    assert oc.collect(CID, live(), "", 1, "Input is too long for requested model.",
                      record={}, selection=[]) is None
    hp.record_context_overflow(CID, "Input is too long for requested model.", 50_000)
    inp = oc.collect(CID, live(), "", 1, "Input is too long for requested model.",
                     record={}, selection=[], server_turn=False)
    assert (inp.sent_tokens, inp.limit) == (50_000, 50_000)


def test_collected_inputs_plan_to_a_record_for_each_kind_of_turn(tmp_path):
    (tmp_path / "written.py").write_text("y = 2\n" * 6000)
    record = {"additionalFiles": ["written.py"], "_autoAddedFiles": ["written.py"]}
    kw = dict(record=record, selection=[], project_root=str(tmp_path))
    # 100k sent against 90k: folding the one hunt is not enough.
    person = oc.record_for(CID, live(), "", 3, REFUSED, server_turn=False, **kw)
    assert person["outcome"] == "card" and person["steps"][0]["kind"] == "fold"
    assert [o["id"] for o in person["options"]] == ["remove_auto_files", "mute_turns"]
    assert person["breakdown"]["toolOutputThisTurn"] == 12_000
    assert person["attempts"][-1]["tokens"] == 100_000
    server = oc.record_for(CID, live(), "", 3, REFUSED, server_turn=True, **kw)
    assert server["decidedBy"] == "server" and server["outcome"] in ("applied", "handoff")
    assert "fold" in [s["kind"] for s in server["steps"]]
    # A failure inside is swallowed.
    assert oc.record_for(CID, None, "", 3, REFUSED) is None


def test_human_messages_are_told_from_tool_results_and_notices():
    assert oc.is_human_message({"role": "user", "content": "hello"})
    assert oc.is_human_message({"role": "user", "content": [{"type": "text", "text": "hi"}]})
    assert not oc.is_human_message({"role": "user", "content": "[System: over budget]"})
    assert not oc.is_human_message({"role": "user", "content": [
        {"toolResult": {"toolUseId": "x", "content": [{"text": "r"}]}}]})
    assert not oc.is_human_message({"role": "assistant", "content": "hello"})
    assert oc.turn_spans([{"role": "assistant", "content": "x"}]) == []


def test_an_unrecovered_refusal_becomes_an_error_chunk_that_carries_the_record():
    chunk = oc.error_chunk(CID, live(), "", 3, REFUSED, record={}, selection=[], server_turn=False)
    assert (chunk["type"], chunk["error"], chunk["can_retry"]) == ("error", "context_size_error", True)
    assert chunk["content"] == REFUSED
    rec = chunk["recovery"]
    assert rec["outcome"] == "card" and rec["limit"] == 90_000 and rec["fitTokens"] == 85_500
    assert oc.relay_fields(chunk) == {"recovery": rec}
    import json
    json.dumps(chunk)                                    # it goes over the wire
    # No record (size unknown): the caller keeps its old error.
    assert oc.error_chunk(CID, live(), "", 3, "Input is too long.", record={}, selection=[]) is None
    assert oc.relay_fields({"type": "error", "content": "x"}) == {}
    assert rec["turnCount"] == 4
    # A server-started turn keeps the plain error until its ladder exists.
    assert oc.error_chunk(CID, live(), "", 3, REFUSED, record={}, selection=[], server_turn=True) is None


def test_previews_cannot_hide_the_error_frame_from_the_client():
    conv = live()
    conv[0]["content"] = "look at ```this``` and \u27e8that\u27e9"
    inp = oc.collect(CID, conv, "", 3, REFUSED, record={}, selection=[], server_turn=False)
    assert inp.turns[0].preview == "look at \'\'\'this\'\'\' and <that>"


def test_the_executor_and_the_server_carry_the_record_to_the_client():
    """Fails until the executor and server diffs are applied."""
    import inspect
    from app.streaming_tool_executor import StreamingToolExecutor
    src = inspect.getsource(StreamingToolExecutor._stream_with_tools_impl)
    assert src.count("overflow_collect.error_chunk(") == 2
    import app.server as server
    assert "relay_fields(chunk)" in inspect.getsource(server)


def test_the_turns_earlier_refusals_lead_the_record():
    conv = live()                                        # prepares the turn (resets history)
    orr.record_attempt(CID, 1, 100_500, "fold")
    orr.record_attempt(CID, 2, 100_200, "hold:mute")
    rec = oc.record_for(CID, conv, "", 3, REFUSED, record={}, selection=[], server_turn=False)
    assert [(a["iteration"], a["tokens"], a.get("recovery")) for a in rec["attempts"]] == [
        (1, 100_500, "fold"), (2, 100_200, "hold:mute"), (3, 100_000, None)]
    # An explicit history wins over the recorded one.
    inp = oc.collect(CID, conv, "", 3, REFUSED, record={}, selection=[], server_turn=False,
                     prior_attempts=[{"iteration": 9, "tokens": 1, "outcome": "refused"}])
    assert [a["iteration"] for a in inp.prior_attempts] == [9]


def test_a_turn_holding_a_foldable_hunt_is_priced_after_the_fold():
    conv = live()
    inp = oc.collect(CID, conv, "", 3, REFUSED, record={}, selection=[], server_turn=False)
    unfolded = sum(len(str(m["content"])) for m in conv[0:2]) / 4
    assert inp.fold_saving_tokens > 500
    assert inp.turns[0].tokens == pytest.approx(unfolded - inp.fold_saving_tokens, abs=2)
