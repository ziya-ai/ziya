"""Turn-end gate for research rigor (design/research-modes.md).

The prompt alone does not stop an answer from saying "I inferred X; I did
not check Y" (the base prompt forbids it and it still happens).  This is the
harness half: when a turn would end cleanly at deep or exhaustive rigor, a
judge model reads the draft answer and lists its OPEN ITEMS -- claims marked
inferred, assumed or likely, and avenues named but not pursued.  Each is
classed closable (the assistant's tools can settle it) or blocked (needs
access, a fact recorded nowhere readable, a user choice, or an action that
changes something).  While a closable item remains, the turn continues with
the list injected.  Parked beads count as open items once each.

``app.utils.research_offer`` is the older, narrower backstop (an ending
*offer* to investigate); it is unchanged and still runs at every rigor.

At standard rigor, and with no research mode at all, ``at_turn_end`` returns
``end`` without calling anything: that is the behaviour before this module.

Fail direction: the judge is retried once; if it still fails the turn ends
with a visible notice that the completeness check did not run.  A silent
pass would report an unchecked answer as checked.
"""
from __future__ import annotations

import json
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional, Set

from app.utils.logging_utils import logger
from app.utils.research_mode import QUICK_DISCLAIMER, ResearchMode

JUDGE_CATEGORY = "research_gate"

# Decider reasons that are a clean end with an answer in hand.  A turn cut
# short (runaway loop, repetition, refusal, iteration cap, output cap) is
# not an answer to audit.
GATE_END_REASONS = frozenset({"no_prefill_end", "short_stable", "complete_response", "stream_end"})

_ANSWER_MAX_CHARS = 40_000
_QUESTION_MAX_CHARS = 6_000
_MAX_ITEMS = 24


@dataclass(frozen=True)
class GatePolicy:
    keep: str                 # 'all' closable items | 'material' ones only
    max_rounds: Optional[int]  # None: until empty
    beads: bool               # parked beads count as open items
    stall_cap: int = 2        # consecutive rounds with no tool work in between


# Standard has no entry: its turn-end behaviour is unchanged.  Giving it
# GatePolicy('material', 1, False) is the "follow up on anything material"
# level in the design; it is not enabled.
POLICIES: Dict[str, GatePolicy] = {
    "deep": GatePolicy(keep="all", max_rounds=4, beads=True),
    "exhaustive": GatePolicy(keep="all", max_rounds=None, beads=True),
}
# A deep parent's child: the deep gate inside its assigned avenue.  Beads
# belong to the lineage's shared tree, which is the parent's to follow.
CHILD_POLICY = GatePolicy(keep="all", max_rounds=4, beads=False)
_CHILD_SCOPE_NOTE = (
    "NOTE: this draft is a report on ONE assigned avenue of a larger "
    "investigation. Avenues it lists as recommended further avenues, outside "
    "that assignment, are NOT open items. Judge only what it says about its "
    "own avenue.\n\n")


@dataclass
class OpenItem:
    text: str
    kind: str = "inferred"        # inferred | unpursued | bead
    closable: bool = True
    material: bool = True
    reason: str = ""


@dataclass
class GateState:
    """Per-turn; the executor makes one and passes it to every call."""
    rounds: int = 0
    stalls: int = 0
    last_continue_iteration: Optional[int] = None
    beads_presented: Set[str] = field(default_factory=set)


@dataclass
class GateOutcome:
    action: str                    # 'end' | 'continue'
    note: Optional[str] = None     # user-role text to inject on 'continue'
    notice: Optional[str] = None   # text shown to the user, either action
    kept: List[OpenItem] = field(default_factory=list)
    blocked: List[OpenItem] = field(default_factory=list)


_END = GateOutcome("end")

_SYSTEM_PROMPT = """\
You audit a DRAFT ANSWER written by an AI assistant for completeness.  The
assistant has tools: it can read files, search code and the web, run
read-only shell commands, query data, and read past conversations.  The user
required that nothing be left inferred or unexplored if the assistant could
have settled it.

List every OPEN ITEM in the draft.  An open item is one of:
- "inferred": a claim the draft itself presents as inferred, assumed,
  likely, probable, apparent, presumed, unverified, untested or not checked
  (including a hypothesis offered as the cause without a test of it);
- "unpursued": an avenue of investigation the draft names but did not follow
  (things it says it did not look at, could check, would confirm, or leaves
  as next steps or further work).

For each item decide:
- "closable": true if the assistant could settle it itself with the tools
  above without changing anything.  false if it needs access or credentials
  the assistant lacks, a fact recorded nowhere it can read, a choice or
  preference only the user can state, or an action that changes something
  (writing, posting, committing, deploying, deleting).  When the draft says
  an item is blocked but gives no reason a tool could not get past, it is
  closable.  Ownership is never a reason: an avenue the draft sets aside
  because it belongs to another team, a vendor or an upstream project, or
  is outside the user's role or responsibility, is "unpursued" and
  closable unless the draft shows it tried to reach it and could not.
- "reason": for a non-closable item, why, in a few words.  Else "".
- "material": true if settling it could change the answer's conclusion or
  what the user would do with it.

Do NOT list: uncertainty that remains after the check was actually made and
is reported with its result; recommendations or design options; questions
asking the user to choose; changes the assistant proposes to make; caveats
about the future; work the draft says it has handed to child conversations
or a running job or Task Card whose report it is waiting for (the report
resumes the investigation).

Reply with JSON only, no prose and no code fence:
{"open_items": [{"text": "<short quote or paraphrase>", "kind": "inferred",
"closable": true, "reason": "", "material": true}]}
If there are none: {"open_items": []}"""


def _text_of(content: Any) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return "\n".join(b.get("text", "") for b in content
                         if isinstance(b, dict) and isinstance(b.get("text"), str))
    return ""


def question_from(messages: Any) -> str:
    """The text of the last user message.  Accepts dicts or message objects."""
    for msg in reversed(list(messages or [])):
        if isinstance(msg, dict):
            role, content = msg.get("role") or msg.get("type"), msg.get("content")
        else:
            role, content = getattr(msg, "type", None), getattr(msg, "content", None)
        if role in ("user", "human"):
            return _text_of(content)[-_QUESTION_MAX_CHARS:]
    return ""


def parse_open_items(reply: Optional[str]) -> Optional[List[OpenItem]]:
    """The judge's items, or None when the reply is not the asked-for JSON."""
    if not reply:
        return None
    start, end = reply.find("{"), reply.rfind("}")
    if start < 0 or end <= start:
        return None
    try:
        data = json.loads(reply[start:end + 1])
    except ValueError:
        return None
    raw = data.get("open_items") if isinstance(data, dict) else None
    if not isinstance(raw, list):
        return None
    items: List[OpenItem] = []
    for entry in raw[:_MAX_ITEMS]:
        if not isinstance(entry, dict):
            continue
        text = str(entry.get("text") or "").strip()
        if not text:
            continue
        kind = entry.get("kind") if entry.get("kind") in ("inferred", "unpursued") else "inferred"
        items.append(OpenItem(
            text=text[:400], kind=kind,
            # Missing or malformed flags read as the stricter value.
            closable=entry.get("closable") is not False,
            material=entry.get("material") is not False,
            reason=str(entry.get("reason") or "").strip()[:200],
        ))
    return items


async def judge_open_items(question: str, answer: str, scope_note: str = "") -> Optional[List[OpenItem]]:
    """Ask the judge; one retry.  None when it could not be asked or its
    reply could not be read."""
    from app.services.model_resolver import call_service_model
    user = (f"{scope_note}USER QUESTION:\n{question[-_QUESTION_MAX_CHARS:] or '(not available)'}\n\n"
            f"DRAFT ANSWER:\n{answer[-_ANSWER_MAX_CHARS:]}")
    for attempt in (1, 2):
        try:
            reply = await call_service_model(
                category=JUDGE_CATEGORY, system_prompt=_SYSTEM_PROMPT,
                user_message=user, max_tokens=2000, temperature=0.0)
        except BaseException as e:  # noqa: BLE001 -- ServiceInfraError is a BaseException
            if isinstance(e, (KeyboardInterrupt, SystemExit, GeneratorExit)):
                raise
            import asyncio
            if isinstance(e, asyncio.CancelledError):
                raise
            logger.warning(f"research gate: judge call failed (attempt {attempt}): {e}")
            continue
        items = parse_open_items(reply)
        if items is not None:
            return items
        logger.warning(f"research gate: unreadable judge reply (attempt {attempt}): {reply[:200]!r}")
    return None


def parked_beads(conversation_id: Optional[str]) -> List[Any]:
    if not conversation_id:
        return []
    try:
        from app.storage.beads import load_bead_tree
        return list(load_bead_tree(conversation_id=conversation_id).parked_beads)
    except Exception as e:  # noqa: BLE001 -- beads are an addition to the gate, not a condition of it
        logger.debug(f"research gate: bead lookup failed: {e}")
        return []


def continue_note(kept: List[OpenItem], rigor: str) -> str:
    lines = []
    for n, item in enumerate(kept, 1):
        label = {"inferred": "inferred, not verified", "unpursued": "named, not pursued",
                 "bead": "thread you noted and set aside"}.get(item.kind, item.kind)
        lines.append(f"{n}. ({label}) {item.text}")
    return (
        f"[System: completeness check, rigor {rigor}. Your draft answer is not accepted yet. "
        "These items are still open and you can close them with your tools:\n"
        + "\n".join(lines) + "\n"
        "Close each one now: run the check, read the source, follow the thread. For a noted "
        "thread that does not bear on the question, say so in one line. Then give the complete "
        "answer again with these resolved; do not answer with only the additions. Do not report "
        "any of them as inferred or as something you could look into. An item may stay open "
        "only if it needs access you lack, a fact recorded nowhere you can read, a choice only "
        "the user can make, or an action that changes something; state which and why. Do not "
        "take any action that changes something.]"
    )


def _open_notice(why: str, kept: List[OpenItem]) -> str:
    listed = "\n".join(f"- {i.text}" for i in kept)
    return f"\n\n---\n*Completeness check: {why}. Still open:*\n{listed}"


def decide(policy: GatePolicy, items: List[OpenItem], state: GateState, *,
           rigor: str, iteration: int, max_iterations: int,
           beads: Optional[List[Any]] = None) -> GateOutcome:
    """Pure: what the gate does with the judge's items.  Updates ``state``
    only when it returns ``continue``."""
    blocked = [i for i in items if not i.closable]
    kept = [i for i in items if i.closable and (policy.keep == "all" or i.material)]
    new_beads = []
    if policy.beads:
        new_beads = [b for b in (beads or []) if getattr(b, "id", None) not in state.beads_presented]
        kept += [OpenItem(text=str(getattr(b, "content", "")), kind="bead") for b in new_beads]
    if not kept:
        return GateOutcome("end", blocked=blocked)
    if iteration >= max_iterations - 1:
        return GateOutcome("end", kept=kept, blocked=blocked,
                           notice=_open_notice("the turn reached its iteration limit", kept))
    if policy.max_rounds is not None and state.rounds >= policy.max_rounds:
        return GateOutcome("end", kept=kept, blocked=blocked, notice=_open_notice(
            f"stopped after {state.rounds} rounds", kept))
    # No tool ran since the last return: the draft was re-asserted, not re-worked.
    stalled = (state.last_continue_iteration is not None
               and iteration - state.last_continue_iteration <= 1)
    stalls = state.stalls + 1 if stalled else 0
    if stalls >= policy.stall_cap:
        return GateOutcome("end", kept=kept, blocked=blocked, notice=_open_notice(
            "the answer was returned unchanged without further investigation", kept))
    state.stalls = stalls
    state.rounds += 1
    state.last_continue_iteration = iteration
    state.beads_presented.update(getattr(b, "id", None) for b in new_beads)
    n = len(kept)
    return GateOutcome(
        "continue", note=continue_note(kept, rigor), kept=kept, blocked=blocked,
        notice=(f"\n\n---\n*Completeness check ({rigor}): {n} open item{'s' if n != 1 else ''}; "
                "continuing the investigation.*\n\n"))


async def at_turn_end(mode: Optional[ResearchMode], state: GateState, *, reason: str,
                      answer: str, messages: Any, conversation_id: Optional[str],
                      iteration: int, max_iterations: int) -> GateOutcome:
    """Called by the executor where a turn is about to end with text."""
    if mode is None or reason not in GATE_END_REASONS or not (answer or "").strip():
        return _END
    child = getattr(mode, "child_of", "") == "deep"
    if mode.rigor == "quick" and not child:
        return GateOutcome("end", notice=QUICK_DISCLAIMER)
    policy = CHILD_POLICY if child else POLICIES.get(mode.rigor)
    if policy is None:
        return _END
    rigor = "deep, assigned avenue" if child else mode.rigor
    items = await judge_open_items(question_from(messages), answer,
                                   _CHILD_SCOPE_NOTE if child else "")
    if items is None:
        return GateOutcome("end", notice=(
            "\n\n---\n*Completeness check did not run (the judge model could not be "
            "reached or gave an unreadable reply). This answer was not checked for open items.*"))
    outcome = decide(policy, items, state, rigor=rigor, iteration=iteration,
                     max_iterations=max_iterations,
                     beads=parked_beads(conversation_id) if policy.beads else None)
    logger.info(
        f"🔬 RESEARCH_GATE: rigor={rigor} round={state.rounds} items={len(items)} "
        f"kept={len(outcome.kept)} blocked={len(outcome.blocked)} -> {outcome.action}")
    return outcome
