"""Holes in the fallback for a conversation too large to draft its own
handoff (HandoffDrawer.openDrafter -> POST .../handoff/drafter ->
app/utils/handoff_drafter.py -> the drafter's first turn ->
handoff_write(target_conversation_id=...)).

Server half of the gaps found 2026-12-01; the client half is
frontend/src/utils/__tests__/handoffDrafterOverflowShapes.test.ts.

1. Two overflow texts this repo itself raises are classified as overflow by
   nothing: ``is_context_overflow_error`` (the one classifier the executor,
   auto_handoff.after_turn and the recovery card agree on) misses them, and
   so does the client regex that decides to fall back.
     - app/utils/custom_bedrock.py:293 replaces the provider's "prompt is too
       long" with "The selected content is too large even for extended
       context ..." once the extended-context retry is refused too.  That
       is the normal first-overflow shape for a Bedrock Claude model with
       ``supports_extended_context``.
     - app/providers/anthropic_direct.py:680 rejects before sending with
       "Estimated input size (N tokens) exceeds the model's effective limit".
   Both are ErrorType.CONTEXT_LIMIT where they arise; the text is what the
   relay carries to the client.

2. A drafter record carries no stored selection (``_selectedFiles``), so a
   window that opens it keeps the previous conversation's checked files
   (ConversationSelectionSync: shownFor(view with selection=null, carried)
   returns the carried files).  The previous conversation is the SOURCE,
   whose working set is what overflowed; the drafter's next window-sent turn
   then carries it.  HandoffDrawer.openDrafter passes checkedItems: [] for
   the first send only.  An empty stored selection makes the tree clear
   deterministically (view.selection == [] -> shown == []).
"""
import time

import pytest

from app.utils.context_debug import is_context_overflow_error
from app.utils.conversation_selection import get_selection, view
from app.utils.handoff_drafter import new_drafter_record

NOW_MS = int(time.time() * 1000)

RAISED_BY_ZIYA = [
    "The selected content is too large even for extended context. Please reduce "
    "the number of files or select smaller files.",
    "Error: The selected content is too large even for extended context. Please "
    "reduce the number of files or select smaller files.",
    "Estimated input size (1,203,400 tokens) exceeds the model's effective limit "
    "(983,616 tokens = 1,000,000 context - 16,384 output). Try reducing the "
    "number of files in context or the number of MCP tools loaded.",
]


@pytest.mark.parametrize("msg", RAISED_BY_ZIYA)
def test_overflow_texts_ziya_raises_are_classified_as_overflow(msg):
    assert is_context_overflow_error(msg), msg


def test_overflow_classifier_still_refuses_throttling_and_memory_ceilings():
    """Positive control for the gate: the new markers must not widen it to
    rate limits or a local model server's memory ceiling."""
    for msg in (
        "ThrottlingException: Too many tokens, please wait before trying again",
        "oMLX prefill memory guard rejected this prompt: Prefill would require ~112 GB peak",
        "Request Entity Too Large",
    ):
        assert not is_context_overflow_error(msg), msg


def test_drafter_record_starts_with_an_empty_stored_selection():
    src = {"id": "s", "title": "Big", "additionalFiles": ["huge.py", "also.py"],
           "_selectedFiles": ["huge.py", "also.py"]}
    rec = new_drafter_record(src, "s", "p1", NOW_MS, drafter_id="d")
    # Stored and empty, not absent: absent means "never stored", and the
    # window then shows the previous conversation's checked files.
    assert get_selection(rec) == []
    v = view(rec)
    assert v["selection"] == [] and v["shown"] == []
    # The working set is still not inherited (tests/test_handoff_drafter.py).
    assert rec["additionalFiles"] == []
