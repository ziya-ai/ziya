"""A turn that ends on an error the server reported is recorded as one.

Conversation 665627e5 (2026-12-07): credentials expired mid-turn.  The
executor yielded an error chunk and returned, so the relay recorded
``end_reason: completed, error: null``.
"""
import asyncio
import inspect
import os
import re
import sys

import pytest

sys.path.insert(0, os.path.dirname(__file__))
from test_chat_turn_relay import collect, content, gen_from, parse, sse, wait_done  # noqa: E402

import app.agents.chat_turn_relay as relay  # noqa: E402

# The frame that turn's record ends with (before ``done``).
AUTH = sse({"error": "AWS credentials have expired.\n\nRun 'mwinit' to refresh.",
            "error_type": "authentication_error", "can_retry": True,
            "retry_message": "AWS credentials have expired."})
DONE = sse({"done": True})
TOOL = sse({"tool_result": {"type": "tool_display", "tool_id": "t1", "result": "ok"}})
HEARTBEAT = sse({"heartbeat": True, "type": "heartbeat"})


@pytest.fixture(autouse=True)
def _clean(tmp_path, monkeypatch):
    monkeypatch.setenv("ZIYA_HOME", str(tmp_path / "home"))
    relay._reset_for_tests()
    yield
    relay._reset_for_tests()


async def _ran(cid, frames):
    await relay.start_turn(cid, gen_from(frames))
    return await wait_done(cid)


@pytest.mark.asyncio
async def test_a_turn_that_ends_on_an_error_frame_is_recorded_as_an_error():
    st = await _ran("e1", [content("working"), TOOL, HEARTBEAT, AUTH, DONE])
    assert st["end_reason"] == "error"
    assert st["error"].startswith("AWS credentials have expired.")
    assert st["cancelled"] is False
    # The frames themselves are unchanged.
    assert [parse(f) for f in await collect("e1")][-2:] == [parse(AUTH), {"done": True}]
    # The disk record, which answers once the turn leaves memory, agrees.
    rec = relay._disk_record("e1")
    assert rec is not None
    disk = relay._from_record(rec)
    assert (disk["end_reason"], disk["active"]) == ("error", False)
    assert disk["error"].startswith("AWS credentials have expired.")


@pytest.mark.asyncio
async def test_a_clean_turn_is_still_completed():
    st = await _ran("e2", [content("working"), TOOL, content("All done."), DONE])
    assert (st["end_reason"], st["error"]) == ("completed", None)


@pytest.mark.asyncio
@pytest.mark.parametrize("after", [content("Recovered."), TOOL], ids=["text", "tool"])
async def test_a_turn_that_went_on_after_an_error_did_not_end_on_it(after):
    st = await _ran("e3", [content("working"), AUTH, after, DONE])
    assert (st["end_reason"], st["error"]) == ("completed", None)


@pytest.mark.asyncio
async def test_text_that_quotes_an_error_and_tool_errors_are_not_turn_errors():
    quoted = content('{"error": "AWS credentials have expired", "error_type": "authentication_error"}')
    tool_error = sse({"error": "command failed", "error_type": "tool_error"})
    in_tool = sse({"tool_result": {"type": "tool_display", "result": 'data: {"error": "x"}'}})
    st = await _ran("e4", [quoted, tool_error, in_tool, DONE])
    assert (st["end_reason"], st["error"]) == ("completed", None)


@pytest.mark.asyncio
async def test_a_stop_after_an_error_keeps_its_own_reason_and_the_error_text():
    gate = asyncio.Event()
    await relay.start_turn("e5", gen_from([content("working"), AUTH, DONE], gate=gate, gate_after=2))
    for _ in range(200):
        if relay.status("e5")["error"]:
            break
        await asyncio.sleep(0.005)
    assert await relay.cancel_turn("e5", reason="stopped") is True
    st = await wait_done("e5")
    assert st["end_reason"] == "stopped" and st["cancelled"] is True
    assert st["error"].startswith("AWS credentials have expired.")


def test_every_error_frame_the_server_writes_has_the_prefix_the_relay_reads():
    import app.server as server
    src = inspect.getsource(server)
    frames = re.findall(r'yield f"data: \{json\.dumps\(\{(.{0,40})', src)
    errors = [f for f in frames if "'error'" in f or "error_type" in f]
    assert len(errors) >= 8                               # control: they were found
    assert all(f.startswith("'error': ") for f in errors), errors
    # ... and json.dumps of such a dict begins with the prefix.
    assert AUTH.startswith(relay._ERROR_PREFIX)
