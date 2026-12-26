"""The two error paths of the turn loop, run (app/agents/turn_loop/).

A model call fails in one of two ways: the provider yields an ``ErrorEvent``
(``stream_error.handle_stream_error``) or the call raises
(``recovery.recover_from_error``).  On both, a refused prompt and a lapsed
credential have recoveries, tried in a fixed order before the error is shown.

These tests drive the real loop with a scripted provider
(tests/test_stream_loop_characterization.py) and put a recorder in place of
each collaborator, so they assert what the loop does: which collaborator it
asks, in what order, with what, and what it does with the answer.  They
replace source-text assertions that read the same contracts out of the
loop's text (in test_auto_handoff, test_fold_gate_units_and_overflow,
test_overflow_resend, test_overflow_resend_off_loop, test_overflow_tool_move,
test_overflow_unattended, test_overflow_collect, test_overflow_hold,
test_overflow_hold_automatic_steps, test_auth_wait_resume,
test_authorization_denied_not_auth and test_read_timeout_credential_probe).
"""
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from app.providers.base import ErrorEvent, ErrorType
from app.utils import overflow_hold
from tests.test_authorization_denied_not_auth import BROKER_403
from tests.test_stream_loop_characterization import (
    EMPTY_CLEAN, TOOL, _FakeTool, _run, _text, _tool_round)

TOO_LONG = "prompt is too long: 250000 tokens > 200000"
CARD = {"type": "error", "error_type": "context_size_error", "content": "the card", "recovery": {}}
FIRST_TOOLS = [{"name": TOOL, "description": "first"}]
MOVED_TOOLS = [{"name": TOOL, "description": "after the move"}]


def _overflow():
    return [ErrorEvent(message=TOO_LONG, error_type=ErrorType.CONTEXT_LIMIT)]


class _Recorder:
    """Stands in for the collaborators; ``order`` is who was asked, in order."""

    def __init__(self, recovered=None, unattended=None, handed_off=False):
        self.order = []
        self.recover_async = AsyncMock(side_effect=self._note("recover", recovered))
        self.unattended = AsyncMock(side_effect=self._note("unattended", unattended))
        self.on_rejection = AsyncMock(side_effect=self._note("on_rejection", handed_off))
        self.error_chunk = MagicMock(side_effect=self._note("error_chunk", CARD))
        self.pressure = MagicMock(side_effect=self._note("pressure", None))
        self.loads = []

    def _note(self, name, value):
        def record(*a, **k):
            self.order.append(name)
            return value
        return record

    def patches(self):
        def sync_recover(*a, **k):
            raise AssertionError("the loop called overflow_resend.recover on the event loop")
        return [patch("app.utils.overflow_resend.recover_async", self.recover_async),
                patch("app.utils.overflow_resend.recover", sync_recover),
                patch("app.utils.overflow_unattended.recover", self.unattended),
                patch("app.utils.auto_handoff.on_rejection", self.on_rejection),
                patch("app.utils.overflow_collect.error_chunk", self.error_chunk),
                patch("app.utils.auto_handoff.at_iteration",
                      AsyncMock(return_value=SimpleNamespace(action=None, notice=None)))]

    def prepare(self, ex):
        ex._record_overflow_pressure = self.pressure

        async def load(*a, **k):
            self.loads.append(k)
            tools = FIRST_TOOLS if len(self.loads) == 1 else MOVED_TOOLS
            return [_FakeTool(TOOL)], list(tools), set(), set(), set()
        ex._load_and_prepare_tools = load


async def _drive(script, rec, **kw):
    prep = kw.pop("prepare", None)

    def prepare(ex):
        rec.prepare(ex)
        if prep:
            prep(ex)
    trace, provider, events, ex = await _run(script, prepare=prepare, patches=rec.patches(),
                                             raw=True, **kw)
    return SimpleNamespace(trace=trace, provider=provider, events=events, ex=ex,
                           text="".join(e.get("content", "") for e in events
                                        if isinstance(e, dict) and e.get("type") == "text"),
                           errors=[e for e in events if isinstance(e, dict) and e.get("type") == "error"])


def _args(mock):
    (a, k), = [(c.args, c.kwargs) for c in mock.call_args_list]
    return a, k


# --------------------------------------------------------------------------- #
# A refused prompt reported as an ErrorEvent
# --------------------------------------------------------------------------- #

@pytest.mark.asyncio
async def test_overflow_event_is_recovered_in_place_first_and_sent_again():
    rec = _Recorder(recovered={"line": "Folded older output."})
    r = await _drive([_overflow(), _text("Answer.")], rec)
    assert rec.order == ["pressure", "recover"]            # nothing further was asked
    assert r.trace["model_calls"] == 2 and "Answer." in r.text
    assert "Folded older output." in r.text and not r.errors
    # What recovery is given: the refused request's conversation and tools.
    (cid, conv, iteration, message), kw = _args(rec.recover_async)
    assert (iteration, message) == (0, TOO_LONG)
    assert conv[0]["role"] == "user"
    assert kw["tools"] == FIRST_TOOLS and kw["allow_tool_move"] is True
    assert kw["all_tools"][0].name == TOOL
    # The pressure is recorded with the provider's message.
    assert rec.pressure.call_args.args[1] == TOO_LONG


@pytest.mark.asyncio
async def test_the_send_after_recovery_is_not_spent_as_an_empty_reply_retry():
    """Sent again as a re-send, not by the empty-reply retry: the turn still
    has both of its plain retries for the two empty replies that follow."""
    rec = _Recorder(recovered={"line": "Folded."})
    r = await _drive([_overflow(), EMPTY_CLEAN, EMPTY_CLEAN, _text("Answer.")], rec)
    assert r.trace["model_calls"] == 4 and "Answer." in r.text


@pytest.mark.asyncio
async def test_a_task_allowlist_forbids_moving_tools_out_of_reach():
    rec = _Recorder(recovered={"line": "Folded."})
    await _drive([_overflow(), _text("Answer.")], rec, tool_allowlist=[TOOL])
    assert _args(rec.recover_async)[1]["allow_tool_move"] is False


@pytest.mark.asyncio
async def test_a_recovery_that_moved_tools_rebuilds_the_tool_list_before_sending():
    rec = _Recorder(recovered={"line": "Moved tools.", "retool": True})
    r = await _drive([_overflow(), _text("Answer.")], rec)
    assert len(rec.loads) == 2                              # rebuilt once, after the move
    assert r.provider.tools_sent[0] == FIRST_TOOLS
    assert r.provider.tools_sent[1] == MOVED_TOOLS


@pytest.mark.asyncio
async def test_the_unattended_ladder_comes_second_and_its_plan_is_sent():
    rec = _Recorder(unattended={"action": "resume", "system_content": "TRIMMED SYSTEM",
                                "line": "Set files aside.", "retool": True})
    r = await _drive([_overflow(), _text("Answer.")], rec)
    assert rec.order == ["pressure", "recover", "unattended"]
    (cid, conv, iteration, message), kw = _args(rec.unattended)
    assert message == TOO_LONG and kw["tools"] == FIRST_TOOLS
    assert r.trace["model_calls"] == 2 and r.provider.systems[1] == "TRIMMED SYSTEM"
    assert r.provider.tools_sent[1] == MOVED_TOOLS and "Set files aside." in r.text


@pytest.mark.asyncio
async def test_a_stopped_ladder_is_not_handed_off_and_the_error_is_shown():
    rec = _Recorder(unattended={"action": "stop"})
    r = await _drive([_overflow(), _text("never sent")], rec)
    assert rec.order == ["pressure", "recover", "unattended", "error_chunk"]
    assert r.trace["model_calls"] == 1 and r.errors == [CARD]


@pytest.mark.asyncio
async def test_the_handoff_path_comes_third_and_a_yes_sends_again():
    rec = _Recorder(handed_off=True)
    r = await _drive([_overflow(), _text("Draft written.")], rec)
    assert rec.order == ["pressure", "recover", "unattended", "on_rejection"]
    (cid, conv, iteration, message), kw = _args(rec.on_rejection)
    assert (iteration, message) == (0, TOO_LONG) and conv[0]["role"] == "user"
    assert r.trace["model_calls"] == 2 and not r.errors


@pytest.mark.asyncio
async def test_when_nothing_recovers_the_error_carries_the_recovery_record():
    rec = _Recorder()
    r = await _drive([_overflow(), _text("never sent")], rec)
    assert rec.order == ["pressure", "recover", "unattended", "on_rejection", "error_chunk"]
    assert r.trace["model_calls"] == 1 and r.errors == [CARD]
    kw = rec.error_chunk.call_args.kwargs
    assert kw["tools"] == FIRST_TOOLS and kw["all_tools"][0].name == TOOL


# --------------------------------------------------------------------------- #
# Mid-turn, a person's refused prompt is held for the card
# --------------------------------------------------------------------------- #

def _hold(decision, seen):
    async def hold_turn(*a, **k):
        seen.append(k)
        yield {"type": "context_recovery", "state": "opened"}
        yield {"type": overflow_hold.DECISION, **decision}
    return hold_turn


@pytest.mark.asyncio
async def test_a_mid_turn_refusal_is_held_and_the_choice_is_applied_and_sent():
    rec, seen = _Recorder(), []
    decision = {"resume": True, "quiet": False, "system_content": "SYSTEM WITHOUT FILES",
                "line": "Applied your choice.", "retool": True}
    with patch("app.utils.overflow_hold.hold_turn", _hold(decision, seen)):
        r = await _drive([_tool_round("t1"), _overflow(), _text("Resumed.")], rec)
    assert rec.order[-1] == "error_chunk" and len(seen) == 1   # the record, then the hold
    assert seen[0]["tools"] == FIRST_TOOLS and seen[0]["all_tools"][0].name == TOOL
    assert r.trace["model_calls"] == 3 and "Resumed." in r.text and not r.errors
    assert r.provider.systems[2] == "SYSTEM WITHOUT FILES"
    assert r.provider.tools_sent[2] == MOVED_TOOLS             # rebuilt after the resume
    assert any(e.get("type") == "context_recovery" for e in r.events)


@pytest.mark.asyncio
@pytest.mark.parametrize("quiet, shown", [(False, [CARD]), (True, [])])
async def test_a_declined_hold_shows_the_card_unless_quiet(quiet, shown):
    rec, seen = _Recorder(), []
    with patch("app.utils.overflow_hold.hold_turn", _hold({"resume": False, "quiet": quiet}, seen)):
        r = await _drive([_tool_round("t1"), _overflow(), _text("never sent")], rec)
    assert len(seen) == 1 and r.trace["model_calls"] == 2 and r.errors == shown


@pytest.mark.asyncio
async def test_a_refusal_at_the_first_request_is_not_held():
    rec, seen = _Recorder(), []
    with patch("app.utils.overflow_hold.hold_turn", _hold({"resume": True}, seen)):
        r = await _drive([_overflow()], rec)
    assert seen == [] and r.errors == [CARD]


# --------------------------------------------------------------------------- #
# A lapsed credential reported as an ErrorEvent
# --------------------------------------------------------------------------- #

def _auth_wait(resume, seen_waits=None):
    def applies(conversation_id, iteration, **k):
        if seen_waits is not None:
            seen_waits.append(k["throttle_state"].get("auth_waits", 0))
        return True

    def prepare(ex):
        ex._auth_wait_applies = MagicMock(side_effect=applies)

        async def hold(iteration, throttle_state, cancelled):
            throttle_state["auth_waits"] = throttle_state.get("auth_waits", 0) + 1
            yield {"type": "text", "content": "[waiting for credentials]"}
            yield {"type": ex._AUTH_WAIT_DECISION, "resume": resume}
        ex._hold_for_credentials = hold
    return prepare


def _auth_event(message="ExpiredTokenException: the security token has expired"):
    return [ErrorEvent(message=message, error_type=ErrorType.AUTH)]


@pytest.mark.asyncio
async def test_an_auth_event_waits_for_the_credential_and_sends_again():
    r = await _drive([_auth_event(), _text("Back.")], _Recorder(), prepare=_auth_wait(True))
    assert r.trace["model_calls"] == 2 and "Back." in r.text and not r.errors
    assert "[waiting for credentials]" in r.text


@pytest.mark.asyncio
async def test_an_auth_event_not_resumed_shows_the_credential_help():
    r = await _drive([_auth_event(), _text("never sent")], _Recorder(), prepare=_auth_wait(False))
    assert r.trace["model_calls"] == 1
    assert [e.get("error") for e in r.errors] == ["authentication_error"]


@pytest.mark.asyncio
async def test_a_completed_call_gives_a_later_auth_failure_a_fresh_allowance():
    seen = []
    script = [_auth_event(), _tool_round("t1"), _auth_event(), _text("Done.")]
    r = await _drive(script, _Recorder(), prepare=_auth_wait(True, seen))
    assert r.trace["model_calls"] == 4
    assert seen == [0, 0]          # the tool round's end of message reset the count


@pytest.mark.asyncio
async def test_a_denied_role_is_not_waited_out():
    calls = []

    def prepare(ex):
        ex._auth_wait_applies = MagicMock(side_effect=lambda *a, **k: calls.append(1) or True)
    r = await _drive([_auth_event(BROKER_403), _text("never sent")], _Recorder(), prepare=prepare)
    assert calls == [] and r.trace["model_calls"] == 1 and len(r.errors) == 1


# --------------------------------------------------------------------------- #
# A model call that raises
# --------------------------------------------------------------------------- #

CID = "conv-error-paths"


@pytest.mark.asyncio
async def test_a_raised_overflow_is_recovered_in_place_and_sent_again():
    rec = _Recorder(recovered={"line": "Folded."})
    r = await _drive([[RuntimeError(TOO_LONG)], _text("Answer.")], rec, conversation_id=CID)
    assert rec.order == ["pressure", "recover"]
    assert rec.pressure.call_args.args == (CID, TOO_LONG)
    (cid, conv, iteration, message), kw = _args(rec.recover_async)
    assert (cid, iteration, message) == (CID, 0, TOO_LONG) and kw["tools"] == FIRST_TOOLS
    assert r.trace["model_calls"] == 2 and "Folded." in r.text and not r.errors


@pytest.mark.asyncio
async def test_a_raised_overflow_that_cannot_recover_carries_the_record():
    rec = _Recorder()
    r = await _drive([[RuntimeError(TOO_LONG)], _text("never sent")], rec, conversation_id=CID)
    assert rec.order == ["pressure", "recover", "error_chunk"]
    assert r.trace["model_calls"] == 1 and r.errors == [CARD]


def _classified(info):
    def prepare(ex):
        ex._classify_and_handle_error = MagicMock(return_value={
            "should_retry": False, "delay": 0, "reduced_max_tokens": None, "error_message": "x",
            "error_chunk": {"type": "error", "content": "classified error"}, **info})
    return prepare


def _both(*preps):
    def prepare(ex):
        for p in preps:
            p(ex)
    return prepare


@pytest.mark.asyncio
async def test_a_raised_auth_failure_waits_and_repeats_the_call():
    r = await _drive([[RuntimeError("expired")], _text("Back.")], _Recorder(),
                     prepare=_both(_classified({"type": "auth"}), _auth_wait(True)))
    assert r.trace["model_calls"] == 2 and "Back." in r.text and not r.errors


@pytest.mark.asyncio
async def test_a_raised_auth_failure_not_resumed_is_shown():
    r = await _drive([[RuntimeError("expired")], _text("never sent")], _Recorder(),
                     prepare=_both(_classified({"type": "auth"}), _auth_wait(False)))
    assert r.trace["model_calls"] == 1 and r.errors == [{"type": "error", "content": "classified error"}]


HELP = "Your credentials have expired. Run mwinit."


def _probe(answer):
    probe = AsyncMock(return_value=answer)

    def prepare(ex):
        ex._credential_failure_behind_timeout = probe
        ex._auth_wait_applies = MagicMock(return_value=False)
    return probe, prepare


@pytest.mark.asyncio
async def test_a_read_timeout_behind_an_expired_credential_is_not_retried():
    probe, prep = _probe(HELP)
    r = await _drive([[RuntimeError("Read timed out")], _text("never sent")], _Recorder(),
                     prepare=_both(_classified({"type": "read_timeout", "should_retry": True}), prep))
    probe.assert_awaited_once()
    assert r.trace["model_calls"] == 1 and HELP in json.dumps(r.errors)


@pytest.mark.asyncio
async def test_a_read_timeout_with_a_good_credential_is_retried():
    probe, prep = _probe(None)
    r = await _drive([[RuntimeError("Read timed out")], _text("After the retry.")], _Recorder(),
                     prepare=_both(_classified({"type": "read_timeout", "should_retry": True}), prep))
    probe.assert_awaited_once()
    assert r.trace["model_calls"] == 2 and "After the retry." in r.text


@pytest.mark.asyncio
async def test_only_a_read_timeout_asks_the_credential_probe():
    probe, prep = _probe(HELP)
    r = await _drive([[RuntimeError("503")], _text("After the retry.")], _Recorder(),
                     prepare=_both(_classified({"type": "transient", "should_retry": True}), prep))
    probe.assert_not_awaited()
    assert r.trace["model_calls"] == 2



@pytest.mark.asyncio
async def test_a_retried_failure_logs_no_traceback_and_a_final_one_logs_it_once():
    """A read timeout retried five times used to print five stacks.  The
    traceback goes to debug while a retry is possible, and to error once."""
    log = MagicMock()
    with patch("app.agents.turn_loop.recovery.logger", log):
        await _drive([[RuntimeError("503")], _text("After the retry.")], _Recorder(),
                     prepare=_classified({"type": "transient", "should_retry": True}))
    assert not [c for c in log.error.call_args_list if "exc_info" in c.kwargs]
    assert [c for c in log.debug.call_args_list if "exc_info" in c.kwargs]     # kept at debug
    log = MagicMock()
    with patch("app.agents.turn_loop.recovery.logger", log):
        await _drive([[RuntimeError("backend exploded")], _text("never sent")], _Recorder(),
                     prepare=_classified({"type": "generic"}))
    with_trace = [c for c in log.error.call_args_list if "exc_info" in c.kwargs]
    assert len(with_trace) == 1 and "backend exploded" in with_trace[0].args[0]
