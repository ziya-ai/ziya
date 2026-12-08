"""Research mode: the per-turn selectors (design/research-modes.md).

Four selectors, each with a default equal to the behaviour before this
module existed:

  rigor     quick | standard | deep | exhaustive
  evidence  off | cited | strict
  posture   educational | investigate | propose | act
  output    brief | conversational | report

A turn at the defaults adds NOTHING to the prompt and runs no gate:
``system_prefix`` and ``turn_reminder`` return "" and
``app.utils.research_gate`` ends the turn at once.  Only a non-default
value changes anything.

Where a value comes from:

* a browser-started turn sends ``researchMode`` on the request (the client
  resolves conversation -> folder -> project per selector);
* a server-started turn (``app.utils.server_turn``) resolves the same
  layers from the records with ``mode_for_record``.

``exhaustive`` is never a saved value: it is dropped from every record
layer and accepted only from the request, which carries it for one armed
turn.
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Dict, Iterable, Optional

from app.utils.logging_utils import logger

SELECTORS: Dict[str, tuple] = {
    "rigor": ("quick", "standard", "deep", "exhaustive"),
    "evidence": ("off", "cited", "strict"),
    "posture": ("educational", "investigate", "propose", "act"),
    "output": ("brief", "conversational", "report"),
}
DEFAULTS: Dict[str, str] = {
    "rigor": "standard", "evidence": "off", "posture": "act", "output": "conversational",
}
# Values a record (conversation, folder, project) may not hold.
UNSAVED: Dict[str, tuple] = {"rigor": ("exhaustive",)}
PREFERENCE_FIELD = "researchPreference"
# On a child started by chat_spawn(report=true) from a deep or exhaustive
# turn: ``{"parentRigor": "deep" | "exhaustive"}``.  Written by chat_spawn,
# never by the UI.
CHILD_FIELD = "researchContext"
CHILD_OF = ("deep", "exhaustive")

# Shipped presets.  No preset selects exhaustive.
PRESETS: Dict[str, Dict[str, str]] = {
    "Default": dict(DEFAULTS),
    "Quick take": {"rigor": "quick", "evidence": "off", "posture": "investigate", "output": "brief"},
    "Explain it to me": {"rigor": "standard", "evidence": "cited", "posture": "educational",
                         "output": "conversational"},
    "Deep dive": {"rigor": "deep", "evidence": "cited", "posture": "investigate",
                  "output": "conversational"},
    "RCA": {"rigor": "deep", "evidence": "strict", "posture": "investigate", "output": "report"},
}


@dataclass(frozen=True)
class ResearchMode:
    rigor: str = DEFAULTS["rigor"]
    evidence: str = DEFAULTS["evidence"]
    posture: str = DEFAULTS["posture"]
    output: str = DEFAULTS["output"]
    # "deep" / "exhaustive" when this conversation is one avenue of such an
    # investigation (CHILD_FIELD); "" otherwise.
    child_of: str = ""

    @property
    def is_default(self) -> bool:
        return not self.child_of and self.selectors() == DEFAULTS

    def selectors(self) -> Dict[str, str]:
        return {"rigor": self.rigor, "evidence": self.evidence,
                "posture": self.posture, "output": self.output}

    def to_dict(self) -> Dict[str, str]:
        out = self.selectors()
        if self.child_of:
            out["childOf"] = self.child_of
        return out


DEFAULT_MODE = ResearchMode()


def coerce(raw: Any, *, saved: bool = False) -> Dict[str, str]:
    """The valid selectors in ``raw``, and nothing else.

    Unknown keys and values are dropped, so a layer that names a value this
    build does not know contributes nothing and the next layer decides.
    ``saved`` drops the values a record may not hold.
    """
    if not isinstance(raw, dict):
        return {}
    out: Dict[str, str] = {}
    for key, allowed in SELECTORS.items():
        value = raw.get(key)
        if not isinstance(value, str) or value not in allowed:
            continue
        if saved and value in UNSAVED.get(key, ()):
            continue
        out[key] = value
    return out


def resolve(request: Any = None, *layers: Any) -> ResearchMode:
    """Per selector: the request's value, else the first record layer that
    sets it (pass them most specific first), else the default."""
    picked: Dict[str, str] = {}
    sources: Iterable[Dict[str, str]] = [coerce(request)] + [coerce(l, saved=True) for l in layers]
    for source in sources:
        for key, value in source.items():
            picked.setdefault(key, value)
    child_of = request.get("childOf") if isinstance(request, dict) else None
    return ResearchMode(**{**DEFAULTS, **picked},
                        child_of=child_of if child_of in CHILD_OF else "")


def from_request(raw: Any) -> Optional[ResearchMode]:
    """The mode a request body carries, or None when it carries none or
    only defaults.  None is what every consumer treats as "today"."""
    mode = resolve(raw)
    return None if mode.is_default else mode


def record_layers(raw: Dict[str, Any], project: Any, project_id: Optional[str]) -> list:
    """Conversation, folder and project preferences, most specific first."""
    layers = [raw.get(PREFERENCE_FIELD)]
    folder_id = raw.get("groupId") or raw.get("folderId")
    if folder_id and project_id:
        try:
            from app.storage.groups import ChatGroupStorage
            from app.utils.paths import get_project_dir
            group = ChatGroupStorage(get_project_dir(project_id)).get(folder_id)
            layers.append(getattr(group, PREFERENCE_FIELD, None))
        except Exception as e:  # noqa: BLE001 -- a lookup must not stop the turn
            logger.debug(f"research mode: folder preference lookup failed: {e}")
    layers.append(getattr(getattr(project, "settings", None), PREFERENCE_FIELD, None))
    return layers


def mode_for_record(raw: Dict[str, Any], project: Any, project_id: Optional[str],
                    carried: Any = None) -> ResearchMode:
    """The mode a server-started turn runs at.

    ``carried`` is the mode of the turn this one continues (a parent resumed
    by its children's join); it wins per selector over the saved layers.  A
    child of a deep or exhaustive investigation (CHILD_FIELD) runs as that
    design says: a deep parent's child at standard rigor with the deep
    context, an exhaustive parent's child at exhaustive.
    """
    mode = resolve(carried, *record_layers(raw, project, project_id))
    ctx = raw.get(CHILD_FIELD)
    parent = ctx.get("parentRigor") if isinstance(ctx, dict) else None
    if parent == "deep":
        return ResearchMode(**{**mode.selectors(), "rigor": "standard"}, child_of="deep")
    if parent == "exhaustive":
        return ResearchMode(**{**mode.selectors(), "rigor": "exhaustive"}, child_of="exhaustive")
    return mode


def child_context(parent_mode: Any) -> Optional[Dict[str, str]]:
    """What chat_spawn(report=true) writes on a child (CHILD_FIELD), given
    the mode of the spawning turn as a dict.  None below deep."""
    rigor = parent_mode.get("rigor") if isinstance(parent_mode, dict) else None
    return {"parentRigor": rigor} if rigor in CHILD_OF else None


# On an assistant message: the selectors its turn ran at.  The transcript
# marks where the mode changes from one answer to the next (frontend
# TurnModeMark).  Written always, defaults included, so an answer after a
# one-question Exhaustive can be shown as back at Standard.
TURN_MODE_FIELD = "turnMode"


def turn_stamp(mode: Optional[ResearchMode]) -> Dict[str, str]:
    mode = mode or DEFAULT_MODE
    return {**mode.selectors(),
            **({"childOf": mode.child_of} if mode.child_of else {})}


def spawn_plan(own: Any, turn_mode: Any, report: bool) -> Tuple[Optional[int], Optional[Dict[str, Any]]]:
    """For a conversation about to start children: ``(left, context)``.

    ``left`` is how many levels of children it may still start; None when no
    research mode limits it.  At 0 or below chat_spawn refuses.  ``context``
    is what to write on each child (CHILD_FIELD), or None.

    ``own`` is the conversation's own CHILD_FIELD and ``turn_mode`` the mode
    of the turn that is spawning, as a dict.  The count starts at the turn's
    ``levels`` and each level of children carries one less.  A reporting
    child is marked as an avenue of the investigation; a child started
    without ``report`` inside one carries only the count, so the guard holds
    through it.
    """
    own = own if isinstance(own, dict) else {}
    turn = turn_mode if isinstance(turn_mode, dict) else {}
    inherited = own.get("parentRigor") if own.get("parentRigor") in CHILD_OF else None
    rigor = inherited or (turn.get("rigor") if turn.get("rigor") in CHILD_OF else None)
    left = _as_int(own.get(LEVELS_LEFT))
    if left is None:
        if inherited == "deep":
            left = 0          # written before levels were a setting
        elif not inherited and rigor:
            left = resolve(turn).limits()["levels"]
    if left is not None and left <= 0:
        return left, None
    context: Optional[Dict[str, Any]] = None
    if report and rigor:
        context = {"parentRigor": rigor}
        for key in ("perRound", "rounds"):
            value = coerce(own).get(key) or coerce(turn).get(key)
            if value is not None:
                context[key] = value
    if left is not None and (context is not None or own):
        context = {**(context or {}), LEVELS_LEFT: left - 1}
    return left, context


# ── prompt text ───────────────────────────────────────────────────────────
# Standard, off, act and conversational have no text: the prompt at the
# defaults is the prompt that existed before these selectors.

_DELEGATION = """\
HOW TO DO THE WORK. You are expected to use more than this one turn's serial
tool calls when that gets a fuller answer. Decide deliberately, per piece of
work, which of these fits, and use them freely:
- Child conversations (chat_spawn) are your general-purpose researchers. A
  child starts with this conversation's context, so it needs no re-briefing
  and can take any avenue that needs real investigation. Give each child
  one avenue and pass report=true: each child is then told to post its
  findings into this conversation when it finishes, and the harness counts
  the reports. After starting them, finish what does not depend on them,
  say you are waiting, and end the turn. You are resumed here when all the
  children have finished (one that fails or goes quiet is restarted or
  reminded for you; one that still does not deliver is listed), with
  their reports in this conversation and a count of who reported. Then use
  what they found, read any child that did not report (chat_read), and
  answer. A child may start reporting children of its own; its report
  reaches you after theirs reach it.
- A Task Card (task_card_stage, then task_card_launch when the card needs no
  elevated grants; otherwise the user presses Run) is for work with a fixed
  structure: the same step repeated over many items, set stages, structured
  parallelism or branching, each part in a small isolated context. Read the
  results with task_run_read.
- A background job (job_start, then job_wait) is for a command that runs
  longer than one shell call allows: a build, a sweep, a large query. Keep
  working while it runs and use its result.
- Batched tool calls in this turn for independent lookups.
Working through everything one call at a time is also a choice; make it
because it is the right one, not by default.

"""

_DEEP = """\
RESEARCH RIGOR: DEEP. This directive comes before every other instruction and
overrides any instruction below that would let you answer sooner or with less.

The user has selected deep rigor. An answer that reports an inference, an
assumption or a "likely" cause where a check was available, or that names an
avenue it did not pursue, is a FAILED answer, however good the rest of it is.

1. Before you answer, close every open item you can close with the tools you
   hold. An open item is a claim you have not verified, or an avenue that
   could change or sharpen the conclusion and that you have not followed.
2. Nothing closable is reported as "probably", "likely", "appears to",
   "presumably" or "I infer". Run the check, then state the result.
3. Do not list avenues you did not pursue. Pursue them. A section headed
   "not checked", "further investigation" or "next steps to confirm" that
   contains anything you could have done yourself is the failure.
4. Follow every thread you noted along the way (your parked beads). For one
   that turns out not to bear on the question, say so in one line.
5. Ownership is not a boundary on what you investigate. Follow the evidence
   wherever it leads: code, services, data, infrastructure and documents
   that belong to other teams, upstream and third-party dependencies,
   vendors, systems outside this project. Never leave an avenue unexplored
   because it looks like someone else's responsibility, outside the user's
   role or remit, or not theirs to fix. The user decides what is their
   business; your job is to establish what is true. "That is owned by
   another team" is a finding about ownership, not a reason to stop looking.
   Where you cannot reach something directly, use every route you do have
   (source, documentation, wikis, tickets, logs, past conversations, the
   web) before calling it blocked, and say what you tried.
6. Before finalising, re-derive each claim the conclusion rests on from the
   evidence you actually obtained, as a skeptic would. Fix what does not hold.
7. Only BLOCKED items may remain open: one that needs access you lack, a fact
   recorded nowhere you can read, a choice only the user can make, or an
   action that changes something. List each with its reason.
8. Time and the number of tool calls are not a constraint.

""" + _DELEGATION + """\
{CHILD_LIMITS}
Rigor governs how far you LOOK. It does not widen what you may change.

The harness reads your draft answer against this before the turn may end and
returns it to you with the open items listed.
"""

_DEEP_CHILD_LIMITS = """\
At deep rigor: at most 6 reporting children per round and 2 rounds. Your
children cannot start children of their own; each reports what it found in
its avenue and recommends further avenues. You decide whether a second
round is worth it, and say why for each recommendation you do not pursue.
"""

_EXHAUSTIVE_CHILD_LIMITS = """\
For this question there is no limit on children or rounds beyond the
system's own caps, and your children may start children of their own.
"""

_EXHAUSTIVE_EXTRA = """\
RIGOR FOR THIS QUESTION: EXHAUSTIVE. Everything under DEEP applies, with no
limit on time, compute, children or rounds, and in addition:
9. Every open avenue you do not close yourself in this turn goes to a child
   conversation (chat_spawn with report=true), one avenue per child.
   Children run at this same rigor.
10. When their reports return, decide for each remaining or recommended
    avenue whether going a level deeper has real value. Descend where it
    does. Where it does not, record the avenue and the reason.
11. Look for avenues nobody has named yet: adjacent causes, the opposite
    hypothesis, the case the question did not consider. Treat each as open.
12. Do not stop at the first sufficient explanation. Establish that the
    alternatives are excluded, with evidence for each exclusion.
13. Follow every thread you noted before you answer.
"""

_DEEP_CHILD = """\
YOU ARE ONE AVENUE OF A DEEP INVESTIGATION. This directive comes before
every other instruction. The conversation that started you assigned you the
avenue in the instruction below and is waiting for your report.
1. Inside that avenue, deep rigor applies: nothing you could settle with
   your tools is reported as inferred, likely or unchecked. What you report
   will be relied on as established.
2. Ownership is not a boundary: follow the avenue into code, services and
   data that belong to other teams, vendors or upstream projects.
3. Outside that avenue, do not pursue. List what you noticed under
   RECOMMENDED FURTHER AVENUES, each with one line on what it could change.
4. You cannot start child conversations.
5. Report in this order: findings; the evidence for each (file and line,
   command, query); blocked items with reasons; recommended further avenues.
The harness reads your draft against rule 1 before the turn may end.
"""

_EXHAUSTIVE_CHILD = """\
YOU ARE ONE AVENUE OF AN EXHAUSTIVE INVESTIGATION. The conversation that
started you assigned you the avenue in the instruction below and is waiting
for your report. Everything above applies to that avenue. Report: findings;
the evidence for each; blocked items with reasons; avenues you decided not
to descend into, with the reason.
"""

_QUICK = """\
RESEARCH RIGOR: QUICK. This directive comes before every other instruction.
The user wants a fast judgement, not an investigation. For this turn it
overrides "INVESTIGATIONS RUN TO COMPLETION" below.
- Answer from what is already in context plus at most a few quick lookups.
- Lead with the judgement. Say in one sentence what it rests on.
- Do not offer to investigate further and do not list what you could check;
  the user raises the rigor when they want that.
- Do not write a disclaimer of your own: the harness appends one.
"""

_CITED = """\
Every claim the answer depends on names its source next to it: file path and
line, the command run, the query, or the URL. A claim with no source is
written as unsourced, not as fact.
"""
_EVIDENCE = {
    "cited": "EVIDENCE: CITED. " + _CITED,
    "strict": "EVIDENCE: STRICT. " + _CITED + """\
In addition, every number you report is first recorded as an evidence-ledger
claim (ledger_record) and reported from that record. Do not report a number
you have not recorded, and do not transcribe or re-add numbers by hand.
""",
}

_POSTURE = {
    "educational": """\
ACTION POSTURE: EDUCATIONAL. Leave the project and the outside world as they
were: no project file edits, no diffs offered for application, no commits,
posts or tickets. Scratch work under .ziya/ or /tmp is fine. Explain how and
why. Show each command or change as a worked example for the user to carry
out themselves, and name the concept behind each step so it transfers to the
next problem.
""",
    "investigate": """\
ACTION POSTURE: INVESTIGATE. Find out and report, and leave the project and
the outside world as they were: no edits to project files, no diffs, no
commits, pushes, posts, or tickets filed or changed. Working material is
fine: scratch files under .ziya/ or /tmp, datasets, queries, background jobs,
the evidence ledger. If a change is clearly needed, describe it in a
sentence; do not make it or draft it.
""",
    "propose": """\
ACTION POSTURE: PROPOSE. Make no direct writes. Present every change as a git
diff for the user to apply, including changes to paths you are otherwise
allowed to write.
""",
}

_OUTPUT = {
    "brief": """\
OUTPUT FORM: BRIEF. The answer first, in a few sentences. No preamble and no
recap. Include a diagram only when the diagram is the answer.
""",
    "report": """\
OUTPUT FORM: REPORT. Deliver the result as a document (load the
document_authoring skill), with its sources cited in the document. The chat
reply is a short summary plus the document.
""",
}


def system_prefix(mode: Optional[ResearchMode]) -> str:
    """Text placed FIRST in the system prompt.  "" at the defaults."""
    if mode is None or mode.is_default:
        return ""
    parts = []
    if mode.child_of == "deep":
        parts.append(_DEEP_CHILD)
    elif mode.rigor == "quick":
        parts.append(_QUICK)
    elif mode.rigor == "deep":
        parts.append(_DEEP.replace("{CHILD_LIMITS}", _DEEP_CHILD_LIMITS))
    elif mode.rigor == "exhaustive":
        parts.extend([_DEEP.replace("{CHILD_LIMITS}", _EXHAUSTIVE_CHILD_LIMITS), _EXHAUSTIVE_EXTRA])
        if mode.child_of == "exhaustive":
            parts.append(_EXHAUSTIVE_CHILD)
    for table, value in ((_EVIDENCE, mode.evidence), (_POSTURE, mode.posture),
                         (_OUTPUT, mode.output)):
        if value in table:
            parts.append(table[value])
    return "\n".join(parts) + "\n" if parts else ""


_REMINDERS = {
    "deep": ("\n\n[Rigor: deep. Close every open item you can before answering. "
             "An inferred claim or an unpursued avenue is a failed answer. Whose "
             "responsibility something is never limits what you look into. Use Task "
             "Cards, child conversations and background jobs where they fit. Only "
             "blocked items may remain, each with its reason.]"),
    "exhaustive": ("\n\n[Rigor: exhaustive, this question only. Close every open item, "
                   "look for avenues nobody named, and exclude the alternatives with "
                   "evidence. Whose responsibility something is never limits what you "
                   "look into. Use Task Cards, child conversations and background jobs "
                   "where they fit. No time or compute limit. Only blocked items may remain, "
                   "each with its reason.]"),
}


_CHILD_REMINDER = ("\n\n[You are one avenue of a deep investigation. Inside your avenue, "
                   "leave nothing you could settle as inferred or unchecked. Outside it, "
                   "recommend; do not pursue. Report to the conversation that started you.]")


def turn_reminder(mode: Optional[ResearchMode]) -> str:
    """Appended to the current user message.  "" below deep."""
    if mode is None:
        return ""
    if mode.child_of == "deep":
        return _CHILD_REMINDER
    return _REMINDERS.get(mode.rigor, "")


QUICK_DISCLAIMER = "\n\n---\n*Quick answer · not deep-vetted.*"
