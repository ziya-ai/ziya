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

from dataclasses import dataclass, replace
from typing import Any, Dict, Iterable, Optional, Tuple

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
# Limits on child conversations at deep and exhaustive rigor, set under
# Customize beside Send.  They travel and are saved with the selectors, as
# strings.  ``levels`` is enforced (chat_spawn refuses a level past it); the
# other two are prompt guidance.  0 for perRound or rounds means no limit.
LIMITS: Dict[str, tuple] = {"levels": (1, 5), "perRound": (0, 16), "rounds": (0, 8)}
DEFAULT_LIMITS: Dict[str, Dict[str, int]] = {
    "deep": {"levels": 1, "perRound": 6, "rounds": 2},
    "exhaustive": {"levels": 5, "perRound": 0, "rounds": 0},
}
DEEP_MAX_LEVELS = 3
_LIMIT_FIELD = {"levels": "levels", "perRound": "per_round", "rounds": "rounds"}
# In CHILD_FIELD: levels of children the conversation may still start.
LEVELS_LEFT = "levelsLeft"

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
    # Limits on child conversations (LIMITS).  None: the rigor's default.
    levels: Optional[int] = None
    per_round: Optional[int] = None
    rounds: Optional[int] = None
    # On a child (child_of set): levels of children it may still start.
    levels_left: Optional[int] = None

    @property
    def is_default(self) -> bool:
        return not self.child_of and self.selectors() == DEFAULTS

    def selectors(self) -> Dict[str, str]:
        return {"rigor": self.rigor, "evidence": self.evidence,
                "posture": self.posture, "output": self.output}

    def limits(self) -> Dict[str, int]:
        """Children per round, rounds and levels of children this turn works
        to.  On a child, ``levels`` is what it may still start."""
        rigor = self.child_of or self.rigor
        out = dict(DEFAULT_LIMITS.get(rigor, DEFAULT_LIMITS["deep"]))
        for key, attr in _LIMIT_FIELD.items():
            if getattr(self, attr) is not None:
                out[key] = getattr(self, attr)
        if rigor == "deep":
            out["levels"] = min(out["levels"], DEEP_MAX_LEVELS)
        if self.child_of:
            # A record from before levels were a setting carries no count: a
            # deep child could not spawn, an exhaustive one had the system cap.
            out["levels"] = (self.levels_left if self.levels_left is not None
                             else 0 if self.child_of == "deep" else DEFAULT_LIMITS["exhaustive"]["levels"])
        return out

    def to_dict(self) -> Dict[str, str]:
        out = self.selectors()
        for key, attr in _LIMIT_FIELD.items():
            if getattr(self, attr) is not None:
                out[key] = str(getattr(self, attr))
        if self.child_of:
            out["childOf"] = self.child_of
        if self.levels_left is not None:
            out[LEVELS_LEFT] = str(self.levels_left)
        return out


DEFAULT_MODE = ResearchMode()


def _as_int(value: Any) -> Optional[int]:
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    if isinstance(value, str) and value.isdigit():
        return int(value)
    return None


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
    for key, (low, high) in LIMITS.items():
        number = _as_int(raw.get(key))
        if number is not None and low <= number <= high:
            out[key] = str(number)
    return out


def resolve(request: Any = None, *layers: Any) -> ResearchMode:
    """Per selector: the request's value, else the first record layer that
    sets it (pass them most specific first), else the default."""
    picked: Dict[str, str] = {}
    sources: Iterable[Dict[str, str]] = [coerce(request)] + [coerce(l, saved=True) for l in layers]
    for source in sources:
        for key, value in source.items():
            picked.setdefault(key, value)
    selectors = {key: picked.get(key, DEFAULTS[key]) for key in SELECTORS}
    limits = {_LIMIT_FIELD[key]: int(picked[key]) for key in LIMITS if key in picked}
    child_of = request.get("childOf") if isinstance(request, dict) else None
    if child_of not in CHILD_OF:
        return ResearchMode(**selectors, **limits)
    return ResearchMode(**selectors, **limits, child_of=child_of,
                        levels_left=_as_int(request.get(LEVELS_LEFT)))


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
    if parent not in CHILD_OF:
        return mode
    given = coerce(ctx)
    return replace(
        mode, rigor="standard" if parent == "deep" else "exhaustive", child_of=parent,
        levels_left=_as_int(ctx.get(LEVELS_LEFT)),
        per_round=int(given["perRound"]) if "perRound" in given else mode.per_round,
        rounds=int(given["rounds"]) if "rounds" in given else mode.rounds)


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


def _per_round(count: int) -> str:
    return (f"up to {count} reporting children per round" if count
            else "no limit on reporting children per round")


def _child_limits(mode: "ResearchMode") -> str:
    """The limits paragraph of the deep and exhaustive blocks."""
    lim = mode.limits()
    levels, rounds = lim["levels"], lim["rounds"]
    if levels <= 0:
        return ("You cannot start child conversations from here: the levels of children this\n"
                "investigation allows are used. Close what you can yourself and recommend the\n"
                "rest in your report.\n")
    turns = f"up to {rounds} round{'' if rounds == 1 else 's'}" if rounds else "no limit on rounds"
    head = f"At {mode.rigor} rigor: {_per_round(lim['perRound'])} and {turns}, within the\nsystem's own caps. "
    if levels == 1:
        head += ("Your children cannot start children of their own; each reports\n"
                 "what it found in its avenue and recommends further avenues. ")
    else:
        head += (f"Your children may start children of their own: up to {levels} levels\n"
                 "of children below this conversation, and chat_spawn refuses a level past that.\n"
                 "Each child reports to the conversation that started it and recommends the\n"
                 "avenues it did not take. ")
    return head + ("You decide whether a further round is worth\n"
                   "it, and say why for each recommendation you do not pursue.\n")


def _child_spawn(mode: "ResearchMode") -> str:
    """Rule 4 of the deep child's block."""
    lim = mode.limits()
    left = lim["levels"]
    if left <= 0:
        return "You cannot start child conversations."
    below = ("They cannot start children of their own." if left == 1
             else f"Up to {left} levels of children may run below you.")
    return ("You may hand separable parts of your avenue to child conversations of your\n"
            f"   own: chat_spawn with report=true, {_per_round(lim['perRound'])}. End your turn\n"
            "   after starting them; you are resumed with their reports and report then.\n"
            f"   {below}")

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
4. {CHILD_SPAWN}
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
        parts.append(_DEEP_CHILD.replace("{CHILD_SPAWN}", _child_spawn(mode)))
    elif mode.rigor == "quick":
        parts.append(_QUICK)
    elif mode.rigor == "deep":
        parts.append(_DEEP.replace("{CHILD_LIMITS}", _child_limits(mode)))
    elif mode.rigor == "exhaustive":
        parts.extend([_DEEP.replace("{CHILD_LIMITS}", _child_limits(mode)), _EXHAUSTIVE_EXTRA])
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


# ── a change of mode between answers ──────────────────────────────────────
# At the defaults the prompt says nothing about the selectors, so when a
# restriction ends its text simply disappears, while the answers it shaped
# ("I won't edit files in this mode") stay in the history.  A model reads
# those answers as the standing rule and keeps obeying it.  So the turn
# after a change says what changed and that the old settings have ended.
# The previous answer's mode is its TURN_MODE_FIELD stamp: the browser sends
# it as PREVIOUS_FIELD; a server-started turn reads it from the record.
PREVIOUS_FIELD = "previousTurnMode"

_LABEL = {"rigor": "Rigor", "evidence": "Evidence", "posture": "Action posture",
          "output": "Output form"}
_RULE = {
    "rigor": {
        "quick": "a fast judgement from what is in context and a few lookups",
        "standard": "the depth the rest of this prompt describes",
        "deep": "close every open item you can before answering; the harness checks the draft",
        "exhaustive": ("everything deep requires, plus every remaining avenue pursued "
                       "and the alternatives excluded with evidence"),
    },
    "evidence": {
        "off": "no per-claim citation requirement",
        "cited": "every claim the answer depends on names its source",
        "strict": ("every claim names its source and every number is recorded "
                   "with ledger_record before it is reported"),
    },
    "posture": {
        "educational": ("no project edits, diffs, commits, posts or tickets; explain, "
                        "and show each step as a worked example for the user to carry out"),
        "investigate": ("no edits to project files, no diffs, no commits, pushes, posts "
                        "or tickets; a needed change is described in a sentence"),
        "propose": "no direct writes; every change is a git diff for the user to apply",
        "act": ("make the changes the request calls for: direct writes where the write "
                "policy allows, git diffs elsewhere, as the rest of this prompt describes"),
    },
    "output": {
        "brief": "the answer first, in a few sentences",
        "conversational": "the reply form the rest of this prompt describes",
        "report": "the result delivered as a document, with a short chat summary",
    },
}


def previous_stamp(messages: Any) -> Optional[Dict[str, Any]]:
    """The TURN_MODE_FIELD stamp of the last unmuted assistant message that
    carries one (the frontend's lastTurnStamp), or None."""
    for m in reversed(messages if isinstance(messages, list) else []):
        if not isinstance(m, dict) or m.get("muted") or m.get("role") not in ("assistant", "ai"):
            continue
        stamp = m.get(TURN_MODE_FIELD)
        if isinstance(stamp, dict) and any(k in coerce(stamp) for k in SELECTORS):
            return dict(stamp)
    return None


def transition_notice(previous: Any, mode: Optional[ResearchMode]) -> str:
    """Appended to the current user message on the turn after the mode
    changed: each selector that changed, what its old value required, that
    it has ended, and what applies now.  "" when ``previous`` is no stamp or
    nothing changed.

    On a child of an investigation the rigor line is left out: its own
    block (_DEEP_CHILD / exhaustive) says what rigor it runs at, and the
    copied transcript carries the parent's stamps.
    """
    if not isinstance(previous, dict):
        return ""
    before = coerce(previous)
    if not any(k in before for k in SELECTORS):
        return ""
    was = {k: before.get(k, DEFAULTS[k]) for k in SELECTORS}
    now = (mode or DEFAULT_MODE).selectors()
    keys = [k for k in SELECTORS if was[k] != now[k]]
    if mode is not None and mode.child_of:
        keys = [k for k in keys if k != "rigor"]
    if not keys:
        return ""
    lines = [f"- {_LABEL[k]}: was {was[k].upper()} ({_RULE[k][was[k]]}). That has ENDED. "
             f"Now {now[k].upper()}: {_RULE[k][now[k]]}." for k in keys]
    once = " (set for that question only)" if previous.get("oneShot") is True else ""
    return ("\n\n[Mode change. The previous answer ran under other settings" + once
            + ". What changed, and what applies to this turn:\n" + "\n".join(lines)
            + "\nEarlier answers in this conversation followed the old settings. Do not "
              "take them as the rule for this turn: where one declined, deferred or only "
              "described something because of those settings, that reason no longer "
              "applies. Follow the settings listed here.]")


QUICK_DISCLAIMER = "\n\n---\n*Quick answer · not deep-vetted.*"
