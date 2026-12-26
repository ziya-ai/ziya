"""The turn's feedback inbox (app/agents/turn_loop/feedback.py).

The monitor, drain and poll were closures inside ``_stream_with_tools_impl``.
That the loop still uses them is asserted by four scenarios of
tests/test_stream_loop_characterization.py (pre-end feedback, mid-stream
interrupt, mid-stream stop, feedback through the monitor) and by the wiring
test at the end of this file.
"""
import asyncio
from pathlib import Path

import pytest

from app.agents.turn_loop.feedback import INTERRUPT_NOTICE, FeedbackInbox, stop_notice
from tests.turn_loop_source import executor_module_source

ROOT = Path(__file__).resolve().parents[1]
KEY = "conv-inbox"


class _Server:
    """The three server registries the monitor is handed."""

    def __init__(self):
        self.queues = {}
        self.connections = {}

    def get_queue(self, key):
        return self.queues.setdefault(key, asyncio.Queue())


class _Socket:
    def __init__(self, fail=False):
        self.sent, self.fail = [], fail

    async def send_json(self, payload):
        if self.fail:
            raise RuntimeError("socket closed")
        self.sent.append(payload)


async def _until(cond, timeout=2.0):
    loop = asyncio.get_running_loop()
    end = loop.time() + timeout
    while not cond():
        assert loop.time() < end, "condition not reached"
        await asyncio.sleep(0.01)


async def _started(server, pending=None):
    inbox = FeedbackInbox(KEY, [] if pending is None else pending)
    task = inbox.start(server.get_queue, server.queues, server.connections)
    assert task is inbox.task
    return inbox


async def _stopped(inbox):
    inbox.stop()
    # The monitor absorbs its cancellation after tidying the queue registry.
    await asyncio.wait_for(inbox.task, timeout=2.0)
    assert inbox.task.done()


# -- the pending list ---------------------------------------------------------

def test_drain_empties_the_shared_list_in_place():
    shared = [{"type": "feedback", "message": "a"}, {"type": "interrupt"}]
    inbox = FeedbackInbox(KEY, shared)
    got = inbox.drain()
    assert [g["type"] for g in got] == ["feedback", "interrupt"]
    assert shared == [] and inbox.pending is shared      # same list, cleared
    assert inbox.drain() == []


@pytest.mark.asyncio
async def test_poll_returns_as_soon_as_something_arrives():
    inbox = FeedbackInbox(KEY, [])
    loop = asyncio.get_running_loop()
    loop.call_later(0.05, inbox.pending.append, {"type": "feedback", "message": "late"})
    t0 = loop.time()
    got = await inbox.poll(5.0, poll_interval=0.02)
    assert [g["message"] for g in got] == ["late"]
    assert loop.time() - t0 < 1.0                        # did not wait the budget


@pytest.mark.asyncio
async def test_poll_gives_up_after_its_budget_and_zero_budget_is_one_drain():
    inbox = FeedbackInbox(KEY, [])
    assert await inbox.poll(0.05, poll_interval=0.02) == []
    inbox.pending.append({"type": "interrupt"})
    assert await inbox.poll(0) == [{"type": "interrupt"}]


# -- stop classification -------------------------------------------------------

def test_stop_notice_for_interrupt_stop_message_and_ordinary_feedback():
    assert stop_notice({"type": "interrupt"}) == INTERRUPT_NOTICE
    text = stop_notice({"type": "feedback", "message": "stop"})
    assert text == "\n\n**User feedback:** stop\n**Stopping execution as requested.**\n\n"
    assert stop_notice({"type": "feedback", "message": "use the other file"}) is None
    # Redirection that merely contains the word is not a stop.
    assert stop_notice({"type": "feedback",
                        "message": "stop reading that file and check the tests instead"}) is None


def test_mid_stream_check_peeks_and_an_interrupt_wins():
    inbox = FeedbackInbox(KEY, [{"type": "feedback", "message": "use B"}])
    assert inbox.pending_stop_notice() is None
    assert len(inbox.pending) == 1                       # left for the next drain
    inbox.pending.append({"type": "feedback", "message": "stop"})
    assert inbox.pending_stop_notice() == (
        "\n\n**User feedback:** stop\n**Stopping as requested.**\n\n")
    inbox.pending.append({"type": "interrupt"})
    assert inbox.pending_stop_notice() == INTERRUPT_NOTICE
    assert len(inbox.pending) == 3                       # still nothing drained


# -- the monitor -----------------------------------------------------------------

@pytest.mark.asyncio
async def test_monitor_moves_queue_items_to_the_pending_list_keeping_the_id():
    server = _Server()
    inbox = await _started(server)
    q = server.get_queue(KEY)
    q.put_nowait({"type": "tool_feedback", "message": "narrow it", "feedback_id": "f-9"})
    q.put_nowait({"type": "interrupt"})
    q.put_nowait({"type": "something_else"})             # ignored
    await _until(lambda: len(inbox.pending) == 2)
    assert inbox.pending == [
        {"type": "feedback", "message": "narrow it", "feedback_id": "f-9"},
        {"type": "interrupt"}]
    await _stopped(inbox)


@pytest.mark.asyncio
async def test_monitor_acks_on_every_live_socket_past_a_dead_one():
    server = _Server()
    dead, live = _Socket(fail=True), _Socket()
    server.connections[KEY] = [{"websocket": dead}, {"websocket": live}]
    inbox = await _started(server)
    server.get_queue(KEY).put_nowait(
        {"type": "tool_feedback", "message": "m" * 200, "feedback_id": "f-1"})
    await _until(lambda: live.sent)
    assert live.sent == [{"type": "feedback_status", "status": "queued",
                          "conversation_id": KEY, "feedback_id": "f-1", "message": "m" * 80}]
    assert len(inbox.pending) == 1                       # staged despite the dead socket
    await _stopped(inbox)


@pytest.mark.asyncio
async def test_monitor_follows_a_replaced_queue():
    server = _Server()
    inbox = await _started(server)
    await asyncio.sleep(0.05)                            # waiting on the first queue
    server.queues[KEY] = asyncio.Queue()                 # cleanup + reconnect
    server.queues[KEY].put_nowait({"type": "tool_feedback", "message": "after", "feedback_id": ""})
    await _until(lambda: inbox.pending, timeout=3.0)     # re-fetched within its 1 s wait
    assert inbox.pending[0]["message"] == "after"
    await _stopped(inbox)


@pytest.mark.asyncio
async def test_stopping_drops_an_empty_queue_nobody_listens_to():
    server = _Server()
    inbox = await _started(server)
    await asyncio.sleep(0.02)
    assert KEY in server.queues                          # control: it existed
    await _stopped(inbox)
    assert KEY not in server.queues


@pytest.mark.asyncio
async def test_stopping_keeps_a_queue_with_a_socket_or_with_items():
    server = _Server()
    server.connections[KEY] = [{"websocket": _Socket()}]
    inbox = await _started(server)
    await asyncio.sleep(0.02)
    await _stopped(inbox)
    assert KEY in server.queues


def test_stop_before_start_is_a_no_op():
    FeedbackInbox(None, []).stop()


# -- seam ------------------------------------------------------------------------

def test_the_loop_uses_the_inbox_and_keeps_no_copy():
    src = executor_module_source()
    assert "_inbox = FeedbackInbox(_fb_key, _pending_feedback)" in src
    assert "_inbox.start(" in src and "_inbox.pending_stop_notice()" in src
    assert "async def _feedback_monitor" not in src
    assert "_feedback_monitor_task" not in src
    assert "**User requested stop.**" not in src
    # The inbox is handed the server's shared list, not a list of its own.
    assert "pending_feedback_lists.setdefault(" in src
