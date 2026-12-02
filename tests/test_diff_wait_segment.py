"""A diff-apply hold names itself (design/await-diff-apply.md, "The hold is
a message boundary").

The browser saves the response as a message when the hold starts, under the
hold's ``segment_id``.  The id must be the same on every ``diff_wait`` event
of one hold: the chip re-sends ``waiting`` on each apply, and a reattach
replays them all, so a changing id would save the response more than once.
"""
import asyncio

import pytest

from app.utils import apply_ledger as al
from tests.test_await_diff_apply import (  # noqa: F401 -- isolated is a fixture
    CONV, _diffs_then_end, _final, _of, _ok, _run, _until_waiting, isolated,
)


@pytest.mark.asyncio
async def test_every_event_of_one_hold_carries_the_same_segment_id():
    async def user(provider):
        await _until_waiting(provider)
        al.record(CONV, "app/x.py", _ok())
        await asyncio.sleep(0.8)                      # a second 'waiting' (remaining 1)
        al.record(CONV, "tests/test_x.py", _ok(("1",)))

    _provider, events = await _run([_diffs_then_end(), _final()], user, hold_for_diff_apply=True)
    waits = _of(events, "diff_wait")
    assert [w["state"] for w in waits].count("waiting") >= 2      # the path ran
    assert waits[-1]["state"] == "done"
    ids = {w.get("segment_id") for w in waits}
    assert len(ids) == 1
    (segment,) = ids
    assert isinstance(segment, str) and len(segment) >= 32


@pytest.mark.asyncio
async def test_a_turn_that_is_not_held_sends_no_segment():
    _provider, events = await _run([_diffs_then_end()], hold_for_diff_apply=False)
    assert not _of(events, "diff_wait")
