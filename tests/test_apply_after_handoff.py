"""Applies made in a conversation that has been handed off
(design/await-diff-apply.md, "After a handoff").

Reported 2026-12-03.  A turn was parked in the diff-apply hold, the
conversation was handed off, and hours later its diffs were applied: the
held turn resumed in the conversation the user had left ("All diffs
applied, continuing", then a long verification run), and the continuation's
model was never told.  With no held turn the apply was recorded for the
source, where no turn was going to start, and reached nobody.

Seams, each driven through the real code on both sides:

  * the handoff commit route and the automatic handoff -> the ledger;
  * the ledger -> the executor's hold (the held turn ends, the model is not
    called again in the source);
  * /api/apply-changes -> the ledger -> the note on the continuation's next
    turn, also when the ledger has forgotten the handoff (a restart).
"""
import asyncio
import time

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.utils import apply_ledger as al

from tests.test_await_diff_apply import (  # noqa: F401 -- isolated is an autouse fixture
    CONV, DIFF_X, DIFF_X_ELSEWHERE, RESPONSE, _conv, _diffs_then_end, _final, _of, _ok,
    _run, _until_waiting, isolated,
)
from tests.test_auto_handoff import _clean, _step, _write_draft, start  # noqa: F401
from tests.test_server_turn import B, _disk, _write, env, wait_done  # noqa: F401

NEXT = "conv-continuation"


FENCE = "`" * 3


def _body(fence):
    """The diff inside one fenced block, as the Apply button sends it."""
    return fence.split(FENCE + "diff\n", 1)[1].rsplit(FENCE, 1)[0]


X_BODY = _body(DIFF_X)


@pytest.fixture(autouse=True)
def _records_unread():
    from app.utils import apply_handoff
    apply_handoff._reset_for_tests()
    yield
    apply_handoff._reset_for_tests()


def _next_turn(cid):
    """The note the model of ``cid`` gets with its next user message."""
    conv = [{"role": "user", "content": "next"}]
    return al.begin_turn(cid, conv), conv


# ── ledger ────────────────────────────────────────────────────────────────

def test_an_apply_after_the_handoff_is_reported_to_the_continuation():
    al.begin_turn(CONV, _conv(RESPONSE))
    al.hand_off(CONV, NEXT)
    entry = al.record(CONV, "app/x.py", _ok(), diff=X_BODY)
    assert entry["origin"] == CONV
    assert al.results_since(CONV, 0) == []
    note, conv = _next_turn(NEXT)
    assert "app/x.py" in note and "applied" in note and "2/2 hunks" in note
    assert note.count("[a diff from the conversation this one continues]") == 1
    assert "handoff document" in note
    assert conv[-1]["content"].endswith(note)
    assert _next_turn(NEXT)[0] is None                      # told once
    # Control: a conversation that was not handed off keeps its applies.
    al.record("plain", "app/x.py", _ok(), diff=X_BODY)
    plain, _ = _next_turn("plain")
    assert "app/x.py" in plain and "continues" not in plain
    assert al.results_since(NEXT, al.current_seq() - 1) == []


def test_results_the_source_never_showed_its_model_go_with_the_handoff():
    expected = al.expected_from_text(RESPONSE)["expected"]
    al.record(CONV, "app/x.py", _ok(), diff=X_BODY)
    al.mark_state_reported(CONV, al.wait_state(CONV, expected, 0))
    al.record(CONV, "tests/test_x.py", _ok(("1",)))
    assert al.hand_off(CONV, NEXT) == 1
    assert al.hand_off(CONV, NEXT) == 0                     # the same handoff, noted twice
    note, _ = _next_turn(NEXT)
    assert "tests/test_x.py" in note and "app/x.py" not in note
    # The source keeps its entry: a turn begun there later is told as well.
    back, _ = _next_turn(CONV)
    assert "tests/test_x.py" in back and "continues" not in back


def test_a_carried_apply_does_not_stand_in_for_the_continuations_own_diff():
    al.hand_off(CONV, NEXT)
    al.begin_turn(NEXT, _conv(""))
    expected = al.expected_from_text(DIFF_X_ELSEWHERE)["expected"]
    since = al.current_seq()
    al.record(CONV, "app/x.py", _ok(), diff=X_BODY)         # the source's diff for the same file
    assert al.wait_state(NEXT, expected, since)["remaining"] == ["app/x.py"]
    assert al.settled_parts(NEXT, DIFF_X_ELSEWHERE) == {}
    # The same diff written again by the continuation: applying the
    # source's copy is an apply of it.
    al.record(CONV, "app/x.py", _ok(("1",)), diff=_body(DIFF_X_ELSEWHERE))
    assert al.wait_state(NEXT, expected, since)["complete"]
    assert list(al.settled_parts(NEXT, DIFF_X_ELSEWHERE).values()) == ["applied"]


def test_control_an_unkeyed_apply_made_in_the_conversation_still_counts():
    al.begin_turn(NEXT, _conv(""))
    expected = al.expected_from_text(DIFF_X_ELSEWHERE)["expected"]
    since = al.current_seq()
    al.record(NEXT, "app/x.py", _ok())
    assert al.wait_state(NEXT, expected, since)["complete"]
    assert list(al.settled_parts(NEXT, DIFF_X_ELSEWHERE).values()) == ["applied"]


def test_a_turn_begun_in_the_source_takes_its_applies_back():
    al.hand_off(CONV, NEXT)
    assert al.handed_off_to(CONV) == NEXT
    al.begin_turn(CONV, _conv("carrying on here"))
    assert al.handed_off_to(CONV) is None
    al.record(CONV, "app/x.py", _ok())
    assert [r["path"] for r in al.results_since(CONV, 0)] == ["app/x.py"]
    assert al.results_since(NEXT, 0) == []


def test_a_chain_of_handoffs_and_one_that_was_undone():
    al.hand_off(CONV, NEXT)
    al.hand_off(NEXT, "third")
    assert al.record(CONV, "app/x.py", _ok())["origin"] == CONV
    assert [r["origin"] for r in al.results_since("third", 0)] == [CONV]
    al.undo_hand_off(NEXT, "third")
    assert al.results_since("third", 0) == []
    al.record(CONV, "tests/test_x.py", _ok(("1",)))
    assert [r["path"] for r in al.results_since(NEXT, 0)] == ["tests/test_x.py"]


# ── seam: a turn held in the source ───────────────────────────────────────

@pytest.mark.asyncio
async def test_a_held_turn_stops_waiting_when_its_conversation_is_handed_off():
    async def user(provider):
        await _until_waiting(provider)
        assert len(provider.calls) == 1, "turn did not hold"
        al.record(CONV, "app/x.py", _ok(), diff=X_BODY)     # one of two, before the handoff
        await asyncio.sleep(0.7)
        al.hand_off(CONV, NEXT)
        await asyncio.sleep(0.9)
        al.record(CONV, "tests/test_x.py", _ok(("1",)))     # the other, after it

    provider, events = await _run([_diffs_then_end(), _final()], user, hold_for_diff_apply=True)
    assert len(provider.calls) == 1, "the model was resumed in the conversation that was left"
    waits = _of(events, "diff_wait")
    assert waits[0]["state"] == "waiting"
    assert (waits[-1]["state"], waits[-1]["outcome"]) == ("done", "handed_off")
    assert "All diffs applied" not in "".join(e.get("content", "") for e in _of(events, "text"))
    note, _ = _next_turn(NEXT)
    assert "app/x.py" in note and "tests/test_x.py" in note
    assert note.count("[a diff from the conversation this one continues]") == 2
    assert "no apply recorded" not in note


class _HandedOffWhileResponding(list):
    """The first response's events; the handoff lands while they stream,
    after the turn has begun."""

    def __iter__(self):
        al.hand_off(CONV, NEXT)
        return super().__iter__()


@pytest.mark.asyncio
async def test_a_response_that_ends_after_the_handoff_does_not_start_a_hold():
    script = [_HandedOffWhileResponding(_diffs_then_end()), _final()]
    provider, events = await _run(script, None, hold_for_diff_apply=True)
    assert len(provider.calls) == 1 and not _of(events, "diff_wait")
    assert al.handed_off_to(CONV) == NEXT


# ── seam: the handoff commit (the drawer) ─────────────────────────────────

def test_committing_a_handoff_moves_where_applies_are_reported(env):
    from app.api.handoff import router
    _src, cid = env
    app = FastAPI()
    app.include_router(router)
    al.record(cid, "app/x.py", _ok(), diff=X_BODY)          # applied, not yet shown to the model
    res = TestClient(app).post(
        f"/api/v1/projects/{B}/chats/{cid}/handoff/commit", json={"document": "## State\nhalf done"})
    assert res.status_code == 200, res.text
    kid = res.json()["handedOffTo"]
    assert al.handed_off_to(cid) == kid
    al.record(cid, "tests/test_x.py", _ok(("1",)))          # applied in the source afterwards
    note, _ = _next_turn(kid)
    assert "app/x.py" in note and "tests/test_x.py" in note


# ── seam: the automatic handoff ───────────────────────────────────────────

async def test_an_automatic_handoff_moves_applies_before_the_continuation_starts(env):
    _src, cid = env
    al.record(cid, "app/x.py", _ok(), diff=X_BODY)
    at_start = []

    async def _start(kid, trigger, mode):
        at_start.append((kid, al.handed_off_to(trigger["sourceId"]),
                         [r["path"] for r in al.results_since(kid, 0)]))
        return await start()(kid, trigger, mode)

    await _step(cid, 0, 0.83, start_turn=_start)
    _write_draft(cid)
    step = await _step(cid, 2, 0.86, start_turn=_start)
    assert step.action == "handoff"
    kid = step.continuation_id
    assert at_start == [(kid, kid, ["app/x.py"])]
    await wait_done(kid)
    al.record(cid, "tests/test_x.py", _ok(("1",)))
    note, _ = _next_turn(kid)
    assert "app/x.py" in note and "tests/test_x.py" in note


async def test_a_continuation_that_cannot_start_leaves_the_applies_where_they_were(env):
    _src, cid = env
    await _step(cid, 0, 0.83, start_turn=start(fail=True))
    _write_draft(cid)
    step = await _step(cid, 2, 0.86, start_turn=start(fail=True))
    assert step.action == "continue"
    assert al.handed_off_to(cid) is None
    al.record(cid, "app/x.py", _ok())
    assert [r["path"] for r in al.results_since(cid, 0)] == ["app/x.py"]


# ── seam: /api/apply-changes when the ledger has forgotten the handoff ────

FILE_DIFF = ("diff --git a/app/x.py b/app/x.py\n--- a/app/x.py\n+++ b/app/x.py\n"
             "@@ -1,3 +1,3 @@\n-alpha = 1\n+alpha = 2\n beta = 1\n gamma = 1\n")


def _hand_off_on_disk(cid, kid, created=None):
    now = int(time.time() * 1000) if created is None else created
    _write(B, kid, {"id": kid, "title": "Target (2)", "messages": [], "createdAt": now,
                    "lastActiveAt": now, "_version": now, "branchedFrom": cid,
                    "lineageKind": "handoff", "handoff": {"document": "d", "generatedAt": now}})
    raw = _disk(B, cid)
    raw["handedOffTo"] = kid
    _write(B, cid, raw)


def _apply(root, cid):
    from app.routes.diff_routes import router
    app = FastAPI()
    app.include_router(router)
    return TestClient(app).post("/api/apply-changes", json={
        "diff": FILE_DIFF, "filePath": "app/x.py", "requestId": "r-1",
        "projectRoot": str(root), "conversation_id": cid})


def test_an_apply_route_call_after_a_restart_reaches_the_continuation(env, tmp_path):
    _src, cid = env
    _hand_off_on_disk(cid, "kid-after-restart")
    root = tmp_path / "code"
    (root / "app").mkdir(parents=True)
    (root / "app" / "x.py").write_text("alpha = 1\nbeta = 1\ngamma = 1\n")
    assert al.handed_off_to(cid) is None                    # nothing in memory: a fresh process
    res = _apply(root, cid)
    assert res.status_code == 200, res.text
    assert (root / "app" / "x.py").read_text().startswith("alpha = 2\n")
    assert al.results_since(cid, 0) == []
    note, _ = _next_turn("kid-after-restart")
    assert "app/x.py" in note and "from the conversation this one continues" in note


def test_a_source_the_user_went_on_in_keeps_its_applies_after_a_restart(env):
    from app.utils import apply_handoff
    _src, cid = env
    created = int(time.time() * 1000)
    _hand_off_on_disk(cid, "kid-left-behind", created)
    assert apply_handoff.continuation_on_disk(cid) == "kid-left-behind"   # control
    raw = _disk(B, cid)
    raw["messages"].append({"id": "h9", "role": "human", "content": "one more thing here",
                            "timestamp": created + 5})
    _write(B, cid, raw)
    assert apply_handoff.continuation_on_disk(cid) is None
    assert apply_handoff.restore(cid) is None
    al.record(cid, "app/x.py", _ok())
    assert [r["path"] for r in al.results_since(cid, 0)] == ["app/x.py"]


def test_the_records_are_not_read_for_a_conversation_the_process_knows(env, monkeypatch):
    from app.utils import apply_handoff
    _src, cid = env
    _hand_off_on_disk(cid, "kid-unseen")
    reads = []
    real = apply_handoff.continuation_on_disk
    monkeypatch.setattr(apply_handoff, "continuation_on_disk",
                        lambda c: reads.append(c) or real(c))
    al.begin_turn(cid, _conv("working here"))               # a turn began here in this process
    assert apply_handoff.restore(cid) is None and reads == []
    # Control: an unknown conversation is read once, not on every click.
    al.reset_for_tests()
    assert apply_handoff.restore(cid) == "kid-unseen"
    assert apply_handoff.restore(cid) is None and reads == [cid]
    assert al.handed_off_to(cid) == "kid-unseen"
