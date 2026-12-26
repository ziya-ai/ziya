"""The turn's feedback inbox: what the user says while a turn is running.

A running turn can be sent an interrupt or a message ("use the other
file", "stop").  The server puts each on a per-key asyncio queue; a monitor
task owned by the turn moves it to a *pending list*; the loop drains that
list at its drain points (iteration start, after tools, before ending) and
peeks at it while the model streams.

The pending list is shared: every generator running for the same key binds
the SAME list (``app.server.pending_feedback_lists``), so whichever
generator's monitor captures an item, the generator that is delivering sees
it.  ``FeedbackInbox`` therefore never replaces the list it is given; it
only appends to it and clears it in place.

The server's registries are passed to ``start`` by the caller.  This module
does not import the server.
"""
from __future__ import annotations

import asyncio
from typing import Any, Callable, Dict, List, Optional

from app.utils.feedback_directives import is_stop_directive
from app.utils.logging_utils import get_mode_aware_logger

logger = get_mode_aware_logger(__name__)

INTERRUPT_NOTICE = '\n\n**User requested stop.**\n\n'


def stop_notice(fb: dict, closing: str = "Stopping execution as requested.") -> Optional[str]:
    """The text shown when ``fb`` ends the turn, or None when it does not:
    an interrupt, or a message that is a stop directive (one shared rule,
    ``feedback_directives.is_stop_directive``)."""
    if fb['type'] == 'interrupt':
        return INTERRUPT_NOTICE
    message = fb.get('message', '')
    if is_stop_directive(message):
        return f"\n\n**User feedback:** {message}\n**{closing}**\n\n"
    return None


class FeedbackInbox:
    def __init__(self, key: Optional[str], pending: List[dict]):
        self.key = key
        self.pending = pending
        self.task: Optional["asyncio.Task[None]"] = None

    # -- monitor ------------------------------------------------------------

    def start(self, get_queue: Callable[[str], "asyncio.Queue"],
              queues: Dict[str, "asyncio.Queue"],
              connections: Dict[str, list]) -> "asyncio.Task[None]":
        """Start the monitor task for this inbox's key and return it.

        ``get_queue(key)`` returns the server's feedback queue for the key
        (created on demand); ``queues`` is the registry it lives in;
        ``connections`` maps a key to its live feedback WebSockets."""
        self.task = asyncio.create_task(
            self._monitor(self.key, get_queue, queues, connections))
        logger.debug(f"🔄 FEEDBACK_MONITOR: Started for {self.key}")
        return self.task

    def stop(self) -> None:
        """Cancel the monitor.  Safe before ``start`` and after it ended."""
        if self.task:
            self.task.cancel()

    async def _monitor(self, conv_id: str, get_feedback_queue: Callable[[str], Any],
                       feedback_queues: Dict[str, Any],
                       active_feedback_connections: Dict[str, list]) -> None:
        """Background coroutine that drains the shared feedback queue."""
        _pending_feedback = self.pending
        try:
            while True:
                try:
                    # Re-fetch every loop — the shared per-conversation
                    # queue is created lazily and may be replaced after a
                    # cleanup + client reconnect.  Holding a reference
                    # captured once would strand messages in the new queue.
                    # This also replaces the old conns[0] lookup, which
                    # lost feedback whenever the first socket died with
                    # undelivered items in its private queue.
                    queue = get_feedback_queue(conv_id)

                    # Block for up to 1s, then loop to re-check cancellation
                    try:
                        data = await asyncio.wait_for(queue.get(), timeout=1.0)
                    except asyncio.TimeoutError:
                        continue

                    if data.get('type') == 'interrupt':
                        _pending_feedback.append({'type': 'interrupt'})
                        logger.info(f"🔄 FEEDBACK_MONITOR: Captured interrupt for {conv_id}")
                    elif data.get('type') == 'tool_feedback':
                        msg = data.get('message', '')
                        # The sender's id rides along so the delivery ack
                        # can name the message instead of an 80-char preview.
                        _pending_feedback.append({'type': 'feedback', 'message': msg,
                                                  'feedback_id': data.get('feedback_id', '')})
                        logger.info(f"🔄 FEEDBACK_MONITOR: Captured feedback for {conv_id}: {msg[:60]}")

                        # Best-effort ack over every live socket for this
                        # conversation — the sender may be any of them,
                        # and a dead socket must not block the ack to a
                        # live one.
                        for conn in list(active_feedback_connections.get(conv_id, [])):
                            try:
                                ws = conn.get('websocket')
                                if ws:
                                    await ws.send_json({
                                        'type': 'feedback_status',
                                        'status': 'queued',
                                        'conversation_id': conv_id,
                                        'feedback_id': data.get('feedback_id', ''),
                                        'message': msg[:80],
                                    })
                            except (OSError, RuntimeError, ConnectionError) as ack_err:
                                logger.debug(f"Could not send feedback ack: {ack_err}")
                except asyncio.CancelledError:
                    raise
                except (OSError, RuntimeError, asyncio.QueueEmpty, KeyError) as inner_err:
                    logger.debug(f"Feedback monitor inner error: {inner_err}")
                    await asyncio.sleep(0.5)
        except asyncio.CancelledError:
            logger.debug(f"🔄 FEEDBACK_MONITOR: Stopped for {conv_id}")
            # NOTE: the pending list is the shared per-conversation list
            # (app.server.pending_feedback_lists), so undrained items
            # are NOT lost when this monitor's generator ends — a concurrent
            # or later generator for the same conversation drains the same
            # list.  The old requeue-to-asyncio.Queue dance (and its
            # capture→drain shape re-normalization) is therefore removed;
            # requeuing here would race a concurrent generator mid-drain.
            # Don't leak queues for conversations that never had (or no
            # longer have) a feedback WebSocket: drop the shared queue
            # if it's empty and no sockets remain.
            try:
                if not active_feedback_connections.get(conv_id):
                    q = feedback_queues.get(conv_id)
                    if q is not None and q.empty():
                        del feedback_queues[conv_id]
            except (KeyError, NameError):
                pass

    # -- the pending list -----------------------------------------------------

    def drain(self) -> List[dict]:
        """Atomically drain all pending feedback messages."""
        if not self.pending:
            return []
        drained = self.pending.copy()
        self.pending.clear()
        return drained

    async def poll(self, total_seconds: float, poll_interval: float = 0.3) -> List[dict]:
        """Poll the pending list for up to *total_seconds*, checking
        every *poll_interval*, returning as soon as something arrives.

        Replaces a single fixed-length sleep-then-drain: under event-loop
        contention (many concurrent streams) or host memory pressure, the
        WebSocket → shared asyncio.Queue → monitor round trip
        can take far longer than a short fixed window, and a one-shot
        check has no way to catch a delivery that lands 50ms after it
        gave up. Polling in small increments both catches a late arrival
        without waiting the full budget when feedback shows up early, and
        tolerates a much longer overall budget without the caller stalling
        for that whole duration on the common case (no feedback at all —
        still costs the full budget when nothing arrives, but that path
        already only runs once per turn ending, not per iteration).
        """
        elapsed = 0.0
        while elapsed < total_seconds:
            drained = self.drain()
            if drained:
                return drained
            step = min(poll_interval, total_seconds - elapsed)
            await asyncio.sleep(step)
            elapsed += step
        return self.drain()

    def pending_stop_notice(self) -> Optional[str]:
        """While the model is streaming: the stop text if a pending item
        ends the turn, else None.  PEEKS, never drains: feedback that is
        not a stop stays in the list for the next drain point to inject
        with proper conversation framing.  An interrupt anywhere in the
        list wins over a stop message."""
        if any(fb.get('type') == 'interrupt' for fb in self.pending):
            return INTERRUPT_NOTICE
        stop_fb = next(
            (fb for fb in self.pending
             if fb.get('type') == 'feedback' and is_stop_directive(fb.get('message', ''))),
            None)
        if stop_fb is not None:
            return stop_notice(stop_fb, "Stopping as requested.")
        return None
