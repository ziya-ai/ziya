"""Iteration-budget notices: telling the model how much of its turn is left.

A turn may make at most ``max_iterations`` model calls.  The model is told
when it is running out, so it can wrap up instead of being cut off:

* a proportional tier at 75 / 90 / 95 / 99 % of the budget, each reported
  once, while more than 5 iterations remain;
* an absolute countdown at 5, 2 and 1 iterations remaining, which owns the
  endgame (at small budgets 75 % can already be inside the countdown, and
  the two never both fire on one iteration).

The notices are for the model only.  They are placed in the conversation
(``append_model_notice``) and never streamed as text: streamed, they were
persisted in the reply and replayed in later turns with numbers that were
no longer true.
"""
from __future__ import annotations

from typing import Any, Dict, List, Optional, Set

from app.utils.logging_utils import get_mode_aware_logger

logger = get_mode_aware_logger(__name__)

PROPORTIONAL_TIERS = (0.75, 0.90, 0.95, 0.99)
_TIER_GUIDANCE = {
    0.75: "Consider narrowing your remaining investigation to what matters most.",
    0.90: "Prioritize finishing current work over opening new lines of investigation.",
    0.95: "Stop opening new investigations and begin consolidating your findings.",
    0.99: "Finish now and summarize; you are nearly out of budget.",
}


def iteration_budget_notice(iteration: int, max_iterations: int,
                            fired_tiers: Set[float]) -> Optional[str]:
    """The notice for the iteration about to start, or None.

    ``iteration`` is 0-based.  ``fired_tiers`` is the turn's record of the
    proportional tiers already reported; every tier crossed here is added
    to it, so a coarse step never reports a tier it has already passed.
    """
    remaining = max_iterations - iteration
    if remaining == 5:
        logger.warning("🔔 ITERATION_WARNING: 5 iterations remaining, notifying model")
        return (
            "\n\n⚠️ **Iteration Limit Notice:** You have 5 iterations remaining in this cycle. "
            "Please begin wrapping up your current discovery and prepare to summarize your findings.\n\n"
        )
    if remaining == 2:
        logger.warning("🔔 ITERATION_WARNING: 2 iterations remaining, notifying model")
        return (
            "\n\n⚠️ **Iteration Limit Warning:** You have only 2 iterations remaining in this cycle. "
            "Please conclude your current work and provide a summary of what you've discovered. "
            "Focus on completing your current task rather than starting new explorations.\n\n"
        )
    if remaining == 1:
        logger.warning("🔔 ITERATION_WARNING: Final iteration, notifying model")
        return (
            "\n\n🚨 **FINAL ITERATION:** This is your last iteration in this cycle. "
            "You must provide your final response now. Summarize what you've accomplished and "
            "any remaining recommendations. Do not attempt to use tools in this iteration.\n\n"
        )
    if remaining > 5 and max_iterations > 0:
        consumed = iteration / max_iterations
        crossed = [p for p in PROPORTIONAL_TIERS if consumed >= p and p not in fired_tiers]
        if crossed:
            pct = max(crossed)
            fired_tiers.update(crossed)
            logger.warning(
                f"🔔 ITERATION_WARNING: {int(pct * 100)}% of budget consumed "
                f"({iteration}/{max_iterations}), notifying model"
            )
            return (
                f"\n\n⚠️ **Iteration Budget:** You have used {int(pct * 100)}% of this "
                f"cycle's iteration budget ({iteration} of {max_iterations}); "
                f"{remaining} remain. {_TIER_GUIDANCE[pct]}\n\n"
            )
    return None


def append_model_notice(conversation: List[Dict[str, Any]], notice: str) -> None:
    """Put ``notice`` where the model will read it on its next call.

    A conversation that ends with a user turn gets the notice inside that
    turn: after a tool round the last turn is ``user[tool_result]``, and a
    second consecutive user turn is answered by some models with an empty
    completion.  Otherwise the notice becomes a new user turn.
    """
    last = conversation[-1] if conversation else None
    if last is not None and last.get("role") == "user":
        prev = last.get("content")
        if isinstance(prev, list):
            prev.append({"type": "text", "text": notice})
        elif isinstance(prev, str):
            last["content"] = prev + "\n\n" + notice
        else:
            last["content"] = str(prev) + "\n\n" + notice
    else:
        conversation.append({"role": "user", "content": notice})
