"""The context overflow recovery planner (app/utils/overflow_recovery.py,
design/context-overflow-recovery.md, build step 1).

``plan`` is pure, so these assert on the record it returns: the surface the
card, the inline line and the unattended driver are all rendered from.  Each
"does not" is paired with a control showing the path ran.
"""
import dataclasses

import pytest

from app.utils import overflow_recovery as orx
from app.utils.overflow_recovery import (
    Capability, FileItem, Inputs, Settings, TurnItem, plan,
)
from app.utils.tool_history_rewrite import FoldSettings

from tests.test_tributary_fold import A, H, _quest, _shell, _big

M = 1_000_000


def kinds(rec):
    return [s["kind"] for s in rec["steps"]]


def option(rec, oid):
    return next(o for o in rec["options"] if o["id"] == oid)


SLACK = Capability("mcp:slack", movable_tokens=41_000, movable_count=58)
JIRA = Capability("mcp:jira", movable_tokens=14_000, movable_count=21, kept=("get_jira_issue",))


# ── automatic rungs ───────────────────────────────────────────────────────

def test_fold_and_tool_move_that_fit_end_in_recovered_for_either_starter():
    for who in ("person", "server"):
        rec = plan(Inputs(limit=M, sent_tokens=1_090_000, turn_started_by=who, iteration=22,
                          fold_saving_tokens=140_000, fold_count=31,
                          capabilities=(SLACK, JIRA), overhead_tokens=83_000))
        assert rec["outcome"] == "recovered" and kinds(rec) == ["fold", "tools_within_reach"]
        assert rec["projectedTokens"] == 1_090_000 - 140_000 - 55_000
        assert rec["attempts"][-1] == {"iteration": 22, "tokens": 1_090_000, "outcome": "refused"}
        assert rec["options"] == [] and rec["recommendation"]["destination"] == "resume"
        assert "handoff" in rec["notNeeded"] and "mute" in rec["notNeeded"]
        assert rec["breakdown"]["toolsAndSkills"] == 83_000 - 55_000


def test_used_tools_builtins_and_used_skills_are_never_moved():
    caps = (JIRA,
            Capability("builtin:shadow", movable_tokens=4_000, movable_count=14),
            Capability("skill:docs", movable_tokens=5_000, used=True),
            Capability("skill:review", movable_tokens=6_000),
            Capability("mcp:all-used", movable_tokens=0, kept=("a", "b")))
    rec = plan(Inputs(limit=M, sent_tokens=960_000, capabilities=caps))
    step, = rec["steps"]
    assert [i["key"] for i in step["items"]] == ["mcp:jira", "skill:review"]
    assert step["items"][0]["kept"] == ["get_jira_issue"]
    assert step["savedTokens"] == 20_000
    # The move can be turned off; then nothing is moved and the card appears.
    off = plan(Inputs(limit=M, sent_tokens=960_000, capabilities=caps),
               Settings(auto_tool_move=False))
    assert off["steps"] == [] and off["outcome"] == "card"


# ── the card ──────────────────────────────────────────────────────────────

def _file_heavy(**kw):
    """The mock: 490k selected, 310k auto-added, 1,090k sent."""
    files = (FileItem("app/server.py", 142_000, None, 2),
             FileItem("app/executor.py", 118_000, None, 9),
             FileItem("frontend/chatApi.ts", 61_000, None, None),
             FileItem("misc.py", 169_000, None, 5),
             FileItem("written_a.py", 200_000, "auto", 8),
             FileItem("written_b.py", 110_000, "inherited", None))
    turns = (TurnItem(1, 6_000, "objective", protected=True),
             TurnItem(4, 40_000, "stack trace"), TurnItem(7, 20_000, "detour"),
             TurnItem(9, 3_000, "go", current=True))
    base = dict(limit=M, sent_tokens=1_090_000, iteration=6, files=files, turns=turns,
                fold_saving_tokens=50_000, fold_count=9,
                capabilities=(Capability("mcp:slack", 20_000, 79),),
                tool_output_earlier=140_000, chat_tokens=110_000, overhead_tokens=30_000,
                ast_tokens=10_000, handoff_document_tokens=20_000, has_draft=True)
    base.update(kw)
    return Inputs(**base)


def test_file_heavy_card_recommends_resuming_and_prices_both_destinations():
    rec = plan(_file_heavy())
    assert rec["outcome"] == "card" and kinds(rec) == ["fold", "tools_within_reach"]
    assert rec["breakdown"]["filesSelected"] == 490_000
    assert rec["breakdown"]["filesAuto"] == 310_000
    assert rec["breakdown"]["dominant"] == "files_selected"
    auto = option(rec, "remove_auto_files")
    assert auto["preselected"] and auto["savedTokens"] == 310_000 and auto["appliesTo"] == "either"
    sel = option(rec, "remove_selected_files")
    assert sel["preselected"] is False and sel["savedTokens"] == 0
    # Never referenced first, then longest unreferenced.
    assert [i["path"] for i in sel["items"]][:2] == ["frontend/chatApi.ts", "app/server.py"]
    mute = option(rec, "mute_turns")
    assert mute["appliesTo"] == "resume"
    assert [i["turn"] for i in mute["items"]] == [4, 7]       # not the objective, not this turn
    # Removing the auto-added files is enough to fit: nothing is muted.
    assert mute["preselected"] is False and mute["savedTokens"] == 0
    assert not [i for i in mute["items"] if i["preselected"]]
    d = rec["destinations"]
    assert d["resume"] == {"projectedTokens": 1_020_000 - 310_000, "fits": True}
    assert d["handoff"]["projectedTokens"] == 490_000 + 10_000 + 10_000 + 20_000
    assert d["handoff"]["fits"] and d["handoff"]["hasDraft"]
    assert d["handoff"]["projectedWithAllFiles"] == 840_000
    assert rec["recommendation"]["destination"] == "resume"
    assert rec["recommendation"]["optionIds"] == ["remove_auto_files"]


def test_room_is_made_only_until_the_prompt_fits_and_resuming_at_90_percent_is_recommended():
    """No "comfortable" target: a 65% one was tried and rejected.  The
    smallest muting that fits is pre-selected and resuming is recommended
    even though it leaves the window 90% full and a continuation would start
    at 20%."""
    rec = plan(_history_heavy(turn_started_by="person"))
    mute = option(rec, "mute_turns")
    assert [i["turn"] for i in mute["items"] if i["preselected"]] == [3]
    assert rec["destinations"]["resume"] == {"projectedTokens": 900_000, "fits": True}
    assert rec["destinations"]["handoff"]["projectedTokens"] == 200_000
    assert rec["recommendation"]["destination"] == "resume"
    assert not hasattr(Settings(), "handoff_ratio")
    # Control: the margin is the one figure, and it is a setting.
    tight = plan(_history_heavy(turn_started_by="person"), Settings(fit_margin=0.85))
    assert [i["turn"] for i in option(tight, "mute_turns")["items"] if i["preselected"]] == [3, 4]


def test_800k_of_selected_files_does_not_recommend_handoff():
    files = (FileItem("a.py", 500_000), FileItem("b.py", 300_000, None, 3))
    rec = plan(Inputs(limit=M, sent_tokens=1_050_000, files=files,
                      chat_tokens=200_000, overhead_tokens=30_000,
                      handoff_document_tokens=20_000,
                      turns=(TurnItem(2, 60_000), TurnItem(3, 30_000))))
    assert rec["outcome"] == "card"
    # A continuation would fit, at 85%, but it carries the same files: it
    # is priced honestly and not recommended.
    assert rec["destinations"]["handoff"] == {
        "projectedTokens": 850_000, "fits": True, "projectedWithAllFiles": 850_000,
        "projectedWithNoFiles": 50_000, "hasDraft": False}
    assert rec["destinations"]["resume"]["fits"] is False
    assert rec["recommendation"]["destination"] is None
    assert "Choose files to remove" in rec["recommendation"]["because"]
    assert option(rec, "remove_selected_files")["preselected"] is False
    # Control: the same prompt with the weight in chat does recommend handoff.
    light = plan(Inputs(limit=M, sent_tokens=1_050_000, files=(FileItem("a.py", 50_000),),
                        chat_tokens=950_000, overhead_tokens=30_000,
                        handoff_document_tokens=20_000, turns=(TurnItem(2, 60_000),)))
    assert light["recommendation"]["destination"] == "handoff"
    assert light["destinations"]["handoff"]["fits"]


def test_handoff_is_recommended_only_when_resuming_cannot_fit():
    base = dict(limit=M, iteration=22,
                files=(FileItem("a.py", 100_000), FileItem("w.py", 100_000, "auto")),
                turns=(TurnItem(4, 90_000), TurnItem(11, 60_000)),
                tool_output_this_turn=560_000, chat_tokens=200_000,
                overhead_tokens=20_000, handoff_document_tokens=10_000, has_draft=True)
    # Control: the same prompt 260k smaller fits here at 94% and stays here.
    fits = plan(Inputs(sent_tokens=1_040_000, **base))
    assert fits["breakdown"]["dominant"] == "tool_output_this_turn"
    assert fits["recommendation"]["destination"] == "resume"
    assert fits["projectedTokens"] == 940_000
    rec = plan(Inputs(sent_tokens=1_300_000, **base))
    assert rec["destinations"]["resume"]["fits"] is False
    assert rec["breakdown"]["dominant"] == "tool_output_this_turn"
    assert rec["recommendation"]["destination"] == "handoff"
    assert rec["recommendation"]["optionIds"] == ["remove_auto_files"]
    assert rec["projectedTokens"] == 100_000 + 20_000 + 10_000
    # Muting is still offered for resuming here.
    assert option(rec, "mute_turns")["preselected"]


def test_one_enormous_message_is_named_and_nothing_is_recommended():
    rec = plan(Inputs(limit=200_000, sent_tokens=214_000,
                      turns=(TurnItem(1, 20_000), TurnItem(2, 150_000, "paste", current=True))))
    assert rec["breakdown"]["dominant"] == "one_message"
    assert rec["recommendation"]["destination"] is None
    assert "editing it" in rec["recommendation"]["because"]


def test_largest_items_span_files_turns_and_tool_results():
    rec = plan(_file_heavy(largest_tool_results=(("rg over app/", 400_000),)))
    assert [(i["kind"], i["ref"]) for i in rec["breakdown"]["largest"]] == [
        ("tool_result", "rg over app/"), ("file", "written_a.py"),
        ("file", "misc.py"), ("file", "app/server.py")]


# ── who decides ───────────────────────────────────────────────────────────

def test_a_server_started_turn_applies_the_plan_and_a_persons_gets_the_card():
    person = plan(_file_heavy())
    server = plan(_file_heavy(turn_started_by="server"))
    assert (person["outcome"], person["decidedBy"]) == ("card", "person")
    assert (server["outcome"], server["decidedBy"]) == ("applied", "server")
    assert server["options"] == []
    # Files were the problem: the first rung past the automatic ones is enough.
    assert kinds(server) == ["fold", "tools_within_reach", "files_to_handles"]
    assert server["projectedTokens"] == 710_000
    assert server["notNeeded"] == ["mute", "shed_results", "drop_selected_files", "handoff"]
    # The setting hands a server-started turn back to a person.
    held = plan(_file_heavy(turn_started_by="server"), Settings(server_decides=False))
    assert (held["outcome"], held["decidedBy"], held["turnStartedBy"]) == ("card", "person", "server")


def _history_heavy(**kw):
    turns = (TurnItem(1, 120_000, "assignment", protected=True),
             TurnItem(2, 90_000, "unread report", protected=True),
             TurnItem(3, 200_000, "read report"), TurnItem(4, 80_000), TurnItem(5, 30_000))
    base = dict(limit=M, sent_tokens=1_100_000, turn_started_by="server", turns=turns,
                chat_tokens=900_000, overhead_tokens=30_000, handoff_document_tokens=20_000,
                files=(FileItem("a.py", 150_000, None, 4),))
    base.update(kw)
    return Inputs(**base)


def test_unattended_muting_takes_only_what_is_needed_and_never_a_protected_turn():
    rec = plan(_history_heavy())
    assert rec["outcome"] == "applied" and kinds(rec) == ["mute"]
    # 1,100k -> 950k needs 150k: the 200k read report alone.
    assert [i["turn"] for i in rec["steps"][0]["items"]] == [3]
    assert rec["projectedTokens"] == 900_000
    # More to recover: it goes on to the next largest, still not turns 1 or 2
    # (which are larger than turn 4 and would have been taken first).
    more = plan(_history_heavy(sent_tokens=1_250_000))
    assert [i["turn"] for i in more["steps"][0]["items"]] == [3, 4, 5]


def test_unattended_rungs_run_in_ladder_order_and_stop_when_the_prompt_fits():
    rec = plan(_history_heavy(sent_tokens=1_500_000, shed_tokens=100_000, shed_count=2,
                              tool_output_this_turn=100_000,
                              files=(FileItem("a.py", 150_000, None, 4),
                                     FileItem("b.py", 90_000, None, None),
                                     FileItem("w.py", 40_000, "auto"))))
    assert kinds(rec) == ["files_to_handles", "mute", "shed_results", "drop_selected_files"]
    # 1,500 - 40 - 310 - 100 = 1,050k; the never-referenced file goes first
    # and one more is needed.
    assert [i["path"] for i in rec["steps"][-1]["items"]] == ["b.py", "a.py"]
    assert rec["outcome"] == "applied" and rec["projectedTokens"] == 810_000
    assert rec["notNeeded"] == ["fold", "tools_within_reach", "handoff"]


def test_unattended_handoff_carries_a_trimmed_file_set_whose_start_fits():
    files = (FileItem("old.py", 400_000, None, 1), FileItem("new.py", 300_000, None, 9),
             FileItem("never.py", 250_000, None, None), FileItem("small.py", 40_000, None, 2))
    inp = Inputs(limit=M, sent_tokens=2_400_000, turn_started_by="server", files=files,
                 tool_output_this_turn=1_300_000, overhead_tokens=30_000,
                 handoff_document_tokens=20_000)
    rec = plan(inp)
    assert rec["outcome"] == "handoff" and kinds(rec) == ["handoff"]
    h = rec["destinations"]["handoff"]
    # Most recently used first, as many as fit: only the never-referenced
    # file is left behind.
    assert h["files"] == ["new.py", "small.py", "old.py"]
    assert h["projectedTokens"] == 790_000 and h["fits"]
    assert h["leftBehind"] == ["never.py"]
    # The in-place rungs are not reported as applied: the source keeps its files.
    assert "drop_selected_files" in rec["notNeeded"]
    # Not allowed to hand off, or to drop files: it stops and says why.
    stopped = plan(inp, Settings(allow_handoff=False))
    assert stopped["outcome"] == "stopped" and kinds(stopped) == []
    assert "handing off is not allowed" in stopped["recommendation"]["because"]


def test_nothing_fits_stops_with_the_reason():
    rec = plan(Inputs(limit=200_000, sent_tokens=400_000, turn_started_by="server",
                      overhead_tokens=195_000, tool_output_this_turn=205_000))
    assert rec["outcome"] == "stopped" and rec["recommendation"]["destination"] is None
    assert "a continuation with no files would start at 98%" in rec["recommendation"]["because"]
    assert rec["destinations"]["handoff"]["fits"] is False


def test_dropping_selected_files_can_be_forbidden():
    inp = _history_heavy(sent_tokens=1_500_000,
                         files=(FileItem("a.py", 500_000, None, 4),))
    assert "drop_selected_files" in kinds(plan(inp))
    held = plan(inp, Settings(allow_drop_selected_files=False))
    assert "drop_selected_files" not in kinds(held) and held["outcome"] == "handoff"


# ── deriving inputs ───────────────────────────────────────────────────────

ON = FoldSettings(enabled=True, pressure_ratio=0.8)


def test_fold_dry_run_prices_every_eligible_span_and_changes_nothing():
    hist = [H(), A(_quest()), H(), A(_quest(final="second")), H(), A("mid"), H(), A("later")]
    before = [dict(m) for m in hist]
    n, tokens = orx.fold_dry_run(hist, chars_per_token=4.0, settings=ON)
    assert n == 2 and tokens > 0 and hist == before
    # Beyond what the sent prompt already had folded.
    _n, less = orx.fold_dry_run(hist, chars_per_token=4.0, settings=ON, already_folded_chars=2_000)
    assert less == tokens - 500
    # The grace period holds: the newest quest is not eligible.
    recent = [H(), A("x"), H(), A(_quest())]
    assert orx.fold_dry_run(recent, chars_per_token=4.0, settings=ON) == (0, 0)
    assert orx.fold_dry_run(hist, settings=dataclasses.replace(ON, enabled=False)) == (0, 0)


def test_used_tool_names_reads_saved_blocks_and_live_calls():
    text = "intro\n\n" + _shell("ls", _big("x")) + "\n\ndone"
    names = orx.used_tool_names([text, "", "plain"], live_calls=["mcp_get_jira_issue"])
    assert names == {"run_shell_command", "get_jira_issue"}
    assert orx.used_tool_names(["no tools here"]) == set()


def test_tool_result_chars_counts_each_provider_format_from_an_index():
    conv = [
        {"role": "user", "content": [{"type": "tool_result", "tool_use_id": "a", "content": "x" * 100}]},
        {"role": "assistant", "content": "thinking"},
        {"role": "user", "content": [{"type": "tool_result", "tool_use_id": "b", "content": "y" * 30}]},
        {"role": "tool", "tool_call_id": "c", "content": "z" * 7},
        {"role": "user", "content": [{"toolResult": {"toolUseId": "d", "content": [{"text": "w" * 5}]}}]},
        {"role": "user", "content": "a typed message is not tool output"},
    ]
    assert orx.tool_result_chars(conv) == 142
    assert orx.tool_result_chars(conv, start=1) == 42
