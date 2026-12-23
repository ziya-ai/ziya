"""A delivery ack must name the feedback it delivered by id, not by text.

The ``feedback_delivered`` chunk carried only ``message[:80]``.  The browser
keeps each mid-stream feedback message until an ack retires it, and had to
decide which one an ack meant by testing ``ack.includes(text)``.  Two losses
followed, both silent:

  * With "ok" and "look at the other index" queued, the ack for the second
    retired both.  "ok" was never delivered and never recovered at turn end.
  * Any ack of 80 characters or more could not be matched, so it cleared every
    queued message of the conversation, delivered or not.

The id the browser sends with each message (``feedback_id``) was dropped by
the executor's monitor, so no emitter could return it.  These tests pin every
hop the id crosses: WebSocket payload -> pending item -> ack chunk -> DOM
event -> retention store.  Store behaviour is covered in
frontend/src/utils/__tests__/feedbackRetention.test.ts.
"""

import re
from unittest.mock import AsyncMock

import pytest

from app.utils.feedback_directives import delivered_feedback_ids

EXECUTOR = "app/streaming_tool_executor.py"
TOOL_EXEC = "app/tool_execution.py"
CHAT_API = "frontend/src/apis/chatApi.ts"
COMPOSER = "frontend/src/components/SendChatContainer.tsx"
STORE = "frontend/src/utils/feedbackRetention.ts"


def _read(path: str) -> str:
    return open(path).read()


# ── the helper ────────────────────────────────────────────────────────────

def test_ids_of_a_single_item():
    assert delivered_feedback_ids({"type": "feedback", "message": "ok", "feedback_id": "fb-1"}) == ["fb-1"]


def test_ids_of_a_batch_keep_order():
    items = [{"feedback_id": "fb-2", "message": "b"}, {"feedback_id": "fb-1", "message": "a"}]
    assert delivered_feedback_ids(items) == ["fb-2", "fb-1"]


def test_items_without_an_id_contribute_nothing():
    items = [{"message": "steer"}, {"feedback_id": "", "message": "x"},
             {"feedback_id": None, "message": "y"}, {"feedback_id": "fb-9", "message": "z"}]
    assert delivered_feedback_ids(items) == ["fb-9"]
    assert delivered_feedback_ids({"message": "no id"}) == []
    assert delivered_feedback_ids([]) == []
    assert delivered_feedback_ids(None) == []


def test_ids_are_strings():
    # chat_post and task steering send their own ids; a numeric one must
    # compare equal to what a browser holds as text.
    assert delivered_feedback_ids({"feedback_id": 17}) == ["17"]


# ── hop 1: the monitor keeps the id on the pending item ───────────────────

def test_monitor_keeps_the_feedback_id():
    src = _read(EXECUTOR)
    start = src.index("async def _feedback_monitor")
    monitor = src[start:src.index("def _drain_pending_feedback", start)]
    appended = monitor[monitor.index("_pending_feedback.append({'type': 'feedback'"):]
    appended = appended[:appended.index("})") + 2]
    assert "'feedback_id': data.get('feedback_id'" in appended, (
        "the monitor drops the sender's feedback_id when it stages the "
        "message, so no delivery ack can name it"
    )


# ── hop 2: every ack names ids ────────────────────────────────────────────

def test_every_delivered_ack_carries_feedback_ids():
    seen = 0
    for path in (EXECUTOR, TOOL_EXEC):
        src = _read(path)
        for m in re.finditer(r"'type':\s*'feedback_delivered'", src):
            tail = src[m.start():m.start() + 400]
            payload = tail[:tail.index("}")]
            seen += 1
            assert "'feedback_ids': delivered_feedback_ids(" in payload, (
                f"{path}: a feedback_delivered ack has no feedback_ids, so the "
                f"browser falls back to guessing by text for it: {payload!r}"
            )
    assert seen >= 5, f"expected the five known ack sites, found {seen}"


def test_tool_boundary_does_not_ack():
    """Staging is not delivery: only the executor, at injection, may ack."""
    assert "'feedback_delivered'" not in _read(TOOL_EXEC), (
        "app/tool_execution.py acks feedback when it stages it; a turn ending "
        "before the executor injects the text then loses a message the "
        "browser was told had been delivered"
    )


def test_staged_feedback_is_acked_where_it_is_injected():
    src = _read(EXECUTOR)
    inject = src.index('"[User feedback during tool execution]: {fb_msg}"')
    block = src[inject:src.index("SAFETY CHECK", inject)]
    ack = block.find("'type': 'feedback_delivered'")
    assert ack != -1, "injecting staged feedback sends no delivery ack at all"
    assert "for _fb_item in deferred_feedback_items" in block[:ack]
    assert "delivered_feedback_ids(_fb_item)" in block[ack:]
    assert "deferred_feedback_items.clear()" in block[ack:], (
        "acked items are not cleared, so the next iteration acks them again"
    )
    # The items reach that point from the batch, and teardown forgets them.
    assert "deferred_feedback_items.extend(_batch_outcome.deferred_feedback_items)" in src
    teardown = src[src.index("_staged = list(deferred_feedback_messages)"):]
    teardown = teardown[:teardown.index("FEEDBACK_STAGED_RECOVERY")]
    assert "deferred_feedback_items.clear()" in teardown


def test_batch_carries_staged_items_out():
    from types import SimpleNamespace
    from app.tool_batch import BatchOutcome, _absorb

    item = {"type": "feedback", "message": "ok", "feedback_id": "fb-1"}
    outcome = BatchOutcome()
    _absorb(SimpleNamespace(deferred_feedback=["ok"], deferred_feedback_items=[item]), outcome)
    _absorb(SimpleNamespace(deferred_feedback=[]), outcome)   # a ctx without the field
    assert outcome.deferred_feedback == ["ok"]
    assert outcome.deferred_feedback_items == [item]


def test_batched_acks_name_the_whole_batch():
    """The pre-end paths join several messages into one injection."""
    src = _read(EXECUTOR)
    for joined, items in (("_combined_halluc_fb[:80]", "_halluc_items"),
                          ("combined_feedback[:80]", "_pre_end_items")):
        at = src.index(joined)
        assert f"delivered_feedback_ids({items})" in src[at:at + 200], (
            f"the ack for {joined} does not name every item of its batch"
        )
        # The batch is the drained items themselves, ids included.
        assert re.search(rf"{items} = \[\s*fb for fb in ", src), (
            f"{items} is not built from the drained items"
        )


@pytest.mark.asyncio
async def test_tool_boundary_stages_items_with_their_ids(tmp_path, monkeypatch):
    """Behavioural: the real tool-boundary drain, not its source text."""
    from app.utils import tool_audit_log as audit
    from .test_tool_execution import _make_ctx, _collect_events

    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("ZIYA_HOME", str(tmp_path / "home"))
    (tmp_path / "audit").mkdir()
    monkeypatch.setattr(audit, "_LOG_DIR", tmp_path / "audit")
    monkeypatch.setattr("app.utils.lifecycle_hooks.before_tool", AsyncMock())
    pending = [
        {"type": "feedback", "message": "ok", "feedback_id": "fb-1"},
        {"type": "feedback", "message": "look at the other index", "feedback_id": "fb-2"},
        {"type": "feedback", "message": "from a task steer"},
    ]
    ctx = _make_ctx(project_root=str(tmp_path), mcp_manager=AsyncMock(),
                    drain_feedback_fn=lambda: pending)
    events = await _collect_events(ctx)
    # Staged with their ids, text and items in step, and not yet acked.
    assert [e for e in events if e["type"] == "feedback_delivered"] == []
    assert ctx.deferred_feedback == [p["message"] for p in pending]
    assert ctx.deferred_feedback_items == pending
    assert [delivered_feedback_ids(i) for i in ctx.deferred_feedback_items] == [["fb-1"], ["fb-2"], []]


# ── hop 3: the browser sends its id and receives the ack's ids ────────────

def test_websocket_payload_uses_the_callers_id():
    src = _read(CHAT_API)
    fn = src[src.index("sendFeedback(toolId: string"):]
    fn = fn[:fn.index("disconnect()")]
    assert "feedbackId?: string" in fn
    assert re.search(r"feedback_id:\s*feedbackId \|\|", fn), (
        "sendFeedback ignores the id its caller holds; the ack would return "
        "an id nothing in the browser recorded"
    )


def test_ack_ids_reach_the_dom_event():
    src = _read(CHAT_API)
    at = src.index("unwrappedData.type === 'feedback_delivered'")
    dispatch = src[at:src.index("return;", at)]
    assert "feedbackIds: unwrappedData.feedback_ids" in dispatch, (
        "chatApi drops feedback_ids when it dispatches feedbackDelivered"
    )


# ── hop 4: the composer ties send, record and retire to one id ────────────

def test_composer_sends_and_records_the_same_id():
    src = _read(COMPOSER)
    fn = src[src.index("const sendToolFeedback"):src.index("const handleSend")]
    assert "const feedbackId = newFeedbackId();" in fn
    sends = re.findall(r"sendFeedback\(([^)]*)\)", fn)
    assert sends and all(s.rstrip().endswith("feedbackId") for s in sends), (
        f"a send attempt does not pass the message's id: {sends}"
    )
    assert "recordSentFeedback(currentConversationId, feedbackText, feedbackId)" in fn, (
        "the store records the text without the id that was sent, so an ack "
        "naming that id retires nothing and the text is resubmitted"
    )


def test_composer_hands_the_acks_ids_to_the_store():
    src = _read(COMPOSER)
    handler = src[src.index("const handleDelivered"):src.index("feedbackDelivered', handleDelivered")]
    assert "retireDeliveredFeedback(ackConvId, ack, event.detail.feedbackIds)" in handler


# ── hop 5: the store retires by id when ids are given ─────────────────────

def test_store_retires_by_id_before_text():
    src = _read(STORE)
    fn = src[src.index("export function retireDeliveredFeedback"):]
    fn = fn[:fn.index("\n}\n") + 2]
    ids_at = fn.index("Array.isArray(feedbackIds)")
    text_at = fn.index("ack.includes(")
    assert ids_at < text_at, "the id branch does not take precedence over text matching"
    assert "acked.has(e.id)" in fn
