"""The feedback status chip must describe the conversation on screen.

`feedbackStatus` is a single slot on one SendChatContainer instance shared by
every conversation — the component is not remounted per conversation.  The
texts themselves live in the per-conversation retention store
(frontend/src/utils/feedbackRetention.ts) and recovery lives in
FeedbackRecoveryWatcher; the composer only presents.  Defects this file pins:

  * The only reset (`setFeedbackStatus('idle')`) required
    `!isCurrentlyStreaming`, so switching into a conversation that WAS
    streaming left the previous conversation's "📤 Queued — awaiting model…"
    (or "↩️ Turn ended — sending as a new message") on screen with no path back
    to idle for the rest of the session.
  * The delivered-ack prune was gated on the VIEWED conversation, so an ack
    arriving while the user was looking elsewhere pruned nothing and the
    turn-end recovery re-sent feedback the model had already been given.
  * The "delivered" chip always went idle after 4 s, even when the ack retired
    only part of the queue, so the "Queued (N)" counter vanished while items
    were still waiting.

These tests pin the guards at the seams: the effect must re-derive the chip on
a conversation switch, the prune must key off the ack's conversation, and the
WebSocket ack must carry a conversation id for the frontend to filter on.
Behavioural coverage of the resulting state machine lives in
frontend/src/components/__tests__/feedbackChipLifecycle.test.ts.
"""

import re


COMPOSER = "frontend/src/components/SendChatContainer.tsx"
WATCHER = "frontend/src/components/FeedbackRecoveryWatcher.tsx"
EXECUTOR = "app/streaming_tool_executor.py"


def _composer() -> str:
    return open(COMPOSER).read()


def _chip_effect(src: str) -> str:
    """The [isCurrentlyStreaming, currentConversationId] chip effect, by content."""
    start = src.index("const retainedHere = hasRetainedFeedback(")
    end = src.index("[isCurrentlyStreaming, currentConversationId]", start)
    return src[start:end]


def _delivered_handler(src: str) -> str:
    start = src.index("const handleDelivered")
    return src[start:src.index("feedbackDelivered', handleDelivered")]


# ── the chip is re-derived on a conversation switch ───────────────────────

def test_effect_tracks_which_conversation_the_chip_describes():
    src = _composer()
    assert "feedbackChipConvRef" in src, (
        "nothing records which conversation the status chip currently "
        "describes, so a switch cannot tell a stale chip from a live one"
    )
    effect = _chip_effect(src)
    assert "feedbackChipConvRef.current !== currentConversationId" in effect, (
        "the chip effect does not detect a conversation switch"
    )


def test_reset_is_not_gated_solely_on_not_streaming():
    """The exact shape of the stuck-chip bug.

    `if (!isCurrentlyStreaming && ...)` as the ONLY reset means switching into
    a streaming conversation can never clear another conversation's chip.
    """
    effect = _chip_effect(_composer())
    assert re.search(r"if \(switched \|\|", effect), (
        "the chip reset still requires !isCurrentlyStreaming, so switching "
        "into a streaming conversation leaves the previous conversation's "
        "status text stuck on screen"
    )


def test_retained_check_is_scoped_to_the_viewed_conversation():
    """Feedback held for conversation A must not pin conversation B's chip."""
    effect = _chip_effect(_composer())
    assert "hasRetainedFeedback(currentConversationId)" in effect, (
        "the reset does not ask the retention store about the viewed "
        "conversation, so feedback retained for another conversation can "
        "suppress this conversation's reset"
    )
    assert "retainedHere ? 'queued' : 'idle'" in effect, (
        "a switch does not restore 'queued' for a conversation whose feedback "
        "is still in flight"
    )


def test_composer_does_not_recover_and_the_watcher_takes_per_conversation():
    """The composer sees one conversation; recovery there fires on navigating back."""
    src = _composer()
    assert "pendingFeedbackRef" not in src, (
        "the single-slot pendingFeedbackRef is back: sending feedback in one "
        "conversation discards another's retained copy"
    )
    assert "takeRetainedFeedback" not in src, (
        "the composer claims retained feedback, so it resubmits; that belongs "
        "to FeedbackRecoveryWatcher, which is not gated on the viewed conversation"
    )
    # Positive half: the path that does recover exists and is keyed.
    watcher = open(WATCHER).read()
    assert "takeRetainedFeedback(conversationId)" in watcher


# ── delivered ack prunes by the ACK's conversation, not the viewed one ────

def test_delivered_prune_keys_off_the_ack_conversation():
    handler = _delivered_handler(_composer())
    prune = handler.find("retireDeliveredFeedback(ackConvId")
    assert prune != -1, (
        "the delivered ack does not retire the retained copy under the ack's "
        "own conversation; an ack arriving while the user is elsewhere prunes "
        "nothing and the text is re-sent at turn end"
    )
    gate = handler.find("ackConvId === currentConversationId")
    assert gate != -1 and prune < gate, (
        "the prune sits inside the viewed-conversation gate, so it only runs "
        "for the conversation on screen"
    )


def test_delivered_chip_update_is_still_scoped_to_the_viewed_conversation():
    """The prune widened; the chip must not.  It is one shared slot."""
    handler = _delivered_handler(_composer())
    assert "ackConvId === currentConversationId" in handler, (
        "a delivery ack for a background conversation now lights the chip of "
        "whichever conversation is on screen"
    )


def test_delivered_chip_settles_on_what_is_still_queued():
    """A partial ack leaves items waiting; the chip must go back to 'queued'."""
    handler = _delivered_handler(_composer())
    assert "setFeedbackStatus('delivered')" in handler  # the path exists at all
    assert not re.search(r"setTimeout\(\(\) => setFeedbackStatus\('idle'\)", handler), (
        "the delivered chip goes idle unconditionally after its timeout: with "
        "feedback still retained the 'Queued (N)' counter disappears, and "
        "feedback sent during the timeout has its 'queued' chip wiped"
    )
    timeout = handler[handler.index("setTimeout("):]
    assert "hasRetainedFeedback(" in timeout and "'queued'" in timeout, (
        "the delivered timeout does not consult the retention store"
    )
    assert "prev !== 'delivered'" in timeout, (
        "the delivered timeout overwrites a chip that has since moved on"
    )


def test_a_second_ack_restarts_the_delivered_timer():
    """Two acks inside the window: the first timer must not end the second
    confirmation early."""
    handler = _delivered_handler(_composer())
    clear = handler.find("clearTimeout(deliveredTimerRef.current)")
    arm = handler.find("deliveredTimerRef.current = setTimeout(")
    assert arm != -1, "the delivered timer's handle is not kept, so it cannot be restarted"
    assert clear != -1 and clear < arm, (
        "a new delivery ack does not cancel the previous ack's timer"
    )


def test_teardown_names_the_component_that_recovers():
    """The teardown's comment sent readers to the composer, which no longer
    recovers anything.  (That the log line names FeedbackRecoveryWatcher is
    run in tests/test_turn_loop_feedback_delivery.py.)"""
    src = open("app/agents/turn_loop/end.py").read()
    region = src[src.index("FEEDBACK_STRAGGLER"):src.index("Autocompaction hook")]
    assert "FeedbackRecoveryWatcher" in region
    assert "composer owns the recovery" not in region and "composer auto-submits" not in region


# ── the WebSocket queued ack must be attributable ─────────────────────────

def test_ws_queued_ack_carries_its_conversation_id():
    # Run the monitor (app/agents/turn_loop/feedback.py, moved out of the
    # executor) and read the ack it sends.
    import asyncio
    from app.agents.turn_loop.feedback import FeedbackInbox

    class _Socket:
        sent = []

        async def send_json(self, payload):
            self.sent.append(payload)

    async def run():
        queues, sock = {}, _Socket()
        inbox = FeedbackInbox("conv-7", [])
        inbox.start(lambda k: queues.setdefault(k, asyncio.Queue()), queues,
                    {"conv-7": [{"websocket": sock}]})
        queues.setdefault("conv-7", asyncio.Queue()).put_nowait(
            {"type": "tool_feedback", "message": "hi", "feedback_id": "f"})
        for _ in range(200):
            if sock.sent:
                break
            await asyncio.sleep(0.01)
        inbox.stop()
        return sock.sent

    acks = asyncio.run(run())
    assert acks and acks[0]["type"] == "feedback_status"      # the ack was sent
    assert acks[0].get("conversation_id") == "conv-7", (
        "the feedback_status ack has no conversation id, so the frontend "
        "cannot tell an ack for the viewed conversation from one for a "
        "conversation the user has already left"
    )


def test_frontend_filters_ws_acks_by_conversation():
    src = _composer()
    assert "data.conversation_id !== currentConversationId" in src, (
        "the WebSocket ack handler does not filter by conversation; the "
        "singleton socket follows whichever conversation streamed most "
        "recently, so its ack can light the chip in an unrelated conversation"
    )
    assert "data.conversation_id &&" in src, (
        "the filter drops acks from a backend that does not yet stamp "
        "conversation_id instead of accepting them"
    )
