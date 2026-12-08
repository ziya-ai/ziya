"""A diff-apply hold in a server-started turn is a message boundary
(design/await-diff-apply.md, "The hold is a message boundary").

Reported 2026-11-22: a spawned child (a server-started turn) wrote diffs and
held for them.  Opened in the browser it showed only the "Waiting for N
diffs" chip; the response appeared when the wait was stopped.  For a
browser-started turn the browser saves the response as a message when the
hold starts.  A server-started turn was left out: the record kept a
``streaming`` checkpoint, which the transcript hides while the turn runs,
and the response existed only in the attached tab's live buffer.

``ServerTurnWriter`` now makes the same split from the same ``diff_wait``
frame: what was said before the hold is saved at once as a finished message
(``heldForApply``) under the turn's message id, and what follows is a second
message whose id is the hold's segment id.

Real records, the real relay and the real writer; only the model stream is
replaced.
"""
import asyncio
import time

import app.agents.chat_turn_relay as relay
from app.utils import server_turn as st

from tests.test_server_turn import (  # noqa: F401 -- env is a fixture
    DONE, _answer, env, sse, submit, text, wait_done, wait_for,
)

SEG, SEG2 = "seg-0001", "seg-0002"


def waiting(segment=SEG, remaining=1):
    return sse({"type": "diff_wait", "state": "waiting", "segment_id": segment,
                "total": 1, "remaining": remaining, "remaining_paths": ["a.py"]})


def ended(segment=SEG):
    return sse({"type": "diff_wait", "state": "done", "outcome": "complete",
                "segment_id": segment, "total": 1, "remaining": 0})


async def test_the_response_is_a_finished_message_as_soon_as_the_hold_starts(env):
    src, dst = env
    gate = asyncio.Event()
    # Two text frames inside one checkpoint interval: the periodic save
    # alone would leave "second half" off the record for the whole hold.
    frames = [text("first half, "), text("second half"), waiting(), waiting(remaining=0),
              ended(), text("continued"), DONE]
    await submit(src, dst, frames, {}, gate=gate, gate_after=4)       # parked inside the hold
    first_id = relay.headers_for(dst)[st.SERVER_MESSAGE_ID_HEADER]

    held = await wait_for(lambda: [m for m in _answer(dst) if m.get("heldForApply")])
    assert len(_answer(dst)) == 1
    assert held[0]["id"] == first_id
    assert held[0]["content"] == "first half, second half"
    assert held[0]["turnStatus"] == "complete"                        # not 'streaming': the transcript shows it
    assert relay.status(dst)["active"] is True                        # ... while the turn is still open

    gate.set()
    await wait_done(dst)
    before, after = _answer(dst)
    assert (before["id"], before["content"], before["turnStatus"]) == (
        first_id, "first half, second half", "complete")
    assert before["heldForApply"] is True
    # The continuation: the id a browser derives from the same frame.
    assert (after["id"], after["content"], after["turnStatus"]) == (SEG, "continued", "complete")
    assert "heldForApply" not in after
    assert after["serverTurn"]["turnId"] == before["serverTurn"]["turnId"]


async def test_control_a_turn_with_no_hold_is_one_message(env):
    src, dst = env
    await submit(src, dst, [text("first half, "), text("second half"), DONE], {})
    await wait_done(dst)
    (only,) = _answer(dst)
    assert only["content"] == "first half, second half" and "heldForApply" not in only
    assert only["id"] == relay.headers_for(dst)[st.SERVER_MESSAGE_ID_HEADER]


async def test_a_hold_before_anything_was_said_is_not_a_boundary(env):
    """The browser commits nothing for blank text and keeps the first id;
    the writer must keep it too."""
    src, dst = env
    await submit(src, dst, [waiting(), ended(), text("only text"), DONE], {})
    await wait_done(dst)
    (only,) = _answer(dst)
    assert only["id"] == relay.headers_for(dst)[st.SERVER_MESSAGE_ID_HEADER]
    assert only["content"] == "only text" and "heldForApply" not in only


async def test_stopping_during_the_hold_leaves_the_response_finished(env):
    src, dst = env
    gate = asyncio.Event()
    await submit(src, dst, [text("answer with a diff"), waiting(), text("never")], {},
                 gate=gate, gate_after=2)
    await wait_for(lambda: [m for m in _answer(dst) if m.get("heldForApply")])
    assert await relay.cancel_turn(dst) is True
    await wait_done(dst)
    (only,) = _answer(dst)                                            # no empty second message
    assert only["content"] == "answer with a diff"
    assert only["turnStatus"] == "complete" and only["heldForApply"] is True


async def test_stop_arriving_as_the_hold_save_returns_keeps_the_response_finished(env, monkeypatch):
    """Stop lands after the hold's save is on disk and before the writer
    resumes.  The closing save then rewrote the finished message as
    ``stopped``; the test above hit that window in 3 of 12 runs."""
    src, dst = env
    loop = asyncio.get_running_loop()
    real = st.ServerTurnWriter._persist
    stops = []

    def persist(self, seq, content, status, error, held=False):
        real(self, seq, content, status, error, held)
        if held:
            # Still on the worker thread: the writer has not resumed yet.
            stops.append(asyncio.run_coroutine_threadsafe(relay.cancel_turn(dst), loop).result(3))
            time.sleep(0.05)                    # the cancellation reaches the writer first

    monkeypatch.setattr(st.ServerTurnWriter, "_persist", persist)
    gate = asyncio.Event()
    await submit(src, dst, [text("answer with a diff"), waiting(), text("never")], {},
                 gate=gate, gate_after=2)
    await wait_done(dst)
    assert stops == [True]                      # the stop was delivered inside the window
    (only,) = _answer(dst)
    assert only["content"] == "answer with a diff"
    assert only["turnStatus"] == "complete" and only["heldForApply"] is True


async def test_each_hold_of_a_turn_is_its_own_boundary(env):
    src, dst = env
    frames = [text("one"), waiting(SEG), ended(SEG), text("two"), waiting(SEG2), ended(SEG2),
              text("three"), DONE]
    await submit(src, dst, frames, {})
    await wait_done(dst)
    first_id = relay.headers_for(dst)[st.SERVER_MESSAGE_ID_HEADER]
    assert [(m["id"], m["content"], bool(m.get("heldForApply"))) for m in _answer(dst)] == [
        (first_id, "one", True), (SEG, "two", True), (SEG2, "three", False)]


async def test_a_tool_block_after_the_hold_goes_to_the_second_message(env):
    src, dst = env
    frames = [text("diffs"), waiting(), ended(),
              sse({"tool_start": {"tool_id": "t1", "tool_name": "mcp_file_read",
                                  "display_header": "file read: a.py", "args": {"path": "a.py"}}}),
              sse({"tool_result": {"type": "tool_display", "tool_id": "t1",
                                   "tool_name": "mcp_file_read", "result": "x = 1"}}),
              text("done"), DONE]
    await submit(src, dst, frames, {})
    await wait_done(dst)
    before, after = _answer(dst)
    assert before["content"] == "diffs"
    assert "x = 1" in after["content"] and after["content"].endswith("done")


def test_only_a_waiting_frame_with_a_segment_id_starts_a_boundary():
    assert st._hold_segment(waiting()) == SEG
    assert st._hold_segment(ended()) is None
    assert st._hold_segment(sse({"type": "diff_wait", "state": "waiting"})) is None
    assert st._hold_segment(text('a "diff_wait" in prose')) is None
    assert st._hold_segment(None) is None
