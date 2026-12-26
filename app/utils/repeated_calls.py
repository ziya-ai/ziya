"""Stop a turn that keeps making the same tool call and getting the same answer.

Motivating run (12787dc2, 2026-12-25, a scheduled card on Gemini 3.1 Pro):
one task alternated "rewrite impact_query.sql" with the identical test
command ``slice_q.py ... impact/test.csv ...`` 375 times in one turn over
five and a half hours.  The test returned one of two answers (a ClickHouse
row-limit error, or "1 rows") every time.  Nothing bounded it: the context
window was 1M tokens, the non-interactive iteration cap is 1000, and the
per-call repetitive guard in app/mcp/manager.py only refuses a call
repeated back to back, which this never was.  The task cost $132 and
produced nothing.

The signal is a call (tool name plus exact arguments) returning a result it
has already returned in this turn: that call taught the model nothing.  A
repeat whose result is new (a test rerun after an edit, a status that
changed) is not counted, so an edit-and-rerun loop that is making progress
is never touched.  Over 548 recorded task runs no other one-line command
was repeated within a turn with mostly the same output.

Escalation, per call signature, counting stale repeats (calls whose result
was already seen):

* ``NOTE_AT``: a note in the tool-result turn naming the call and the count.
* ``WARN_AT``: a firm note: stop repeating it, change approach or report.
* ``STOP_AT``: the turn ends (``stream_end`` with reason ``repeated_calls``).
  A Task Card task ending this way is recorded as failed with signature
  ``repeated_calls`` (app/agents/task_executor.py).

Calls that block waiting for something to change (``job_wait``,
``shadow_wait``) are exempt: repeating one with the same arguments is how a
long job is waited on, and each call is bounded by its own timeout.

Pure: no I/O, so the policy is testable on its own.
"""
from __future__ import annotations

import hashlib
import json
import re
from dataclasses import dataclass, field
from typing import Any, Dict, Iterable, List, Optional, Set, Tuple

NOTE_AT = 3
WARN_AT = 6
STOP_AT = 10

STOP_REASON = "repeated_calls"
FAILURE_SIGNATURE = "repeated_calls"

# Waiting tools: the same arguments again is the normal way to keep waiting.
EXEMPT_TOOLS = frozenset({"job_wait", "shadow_wait"})

# Durations vary between otherwise identical runs ("in 1.23s", "412 ms").
_DURATION_RE = re.compile(r"\b\d+(?:\.\d+)?\s?(?:ms|s|sec|secs|seconds)\b")
_WS_RE = re.compile(r"\s+")

_LABEL_MAX = 160


def _base_name(name: str) -> str:
    n = (name or "").strip()
    return n[4:] if n.startswith("mcp_") else n


def call_key(name: str, args: Optional[dict]) -> str:
    try:
        a = json.dumps(args or {}, sort_keys=True, default=str, ensure_ascii=False)
    except (TypeError, ValueError):
        a = repr(args)
    return f"{_base_name(name)}\x00{a}"


def result_fingerprint(result: Any) -> str:
    if isinstance(result, str):
        text = result
    else:
        try:
            text = json.dumps(result, sort_keys=True, default=str, ensure_ascii=False)
        except (TypeError, ValueError):
            text = repr(result)
    text = _WS_RE.sub(" ", _DURATION_RE.sub("<t>", text)).strip()
    return hashlib.sha1(text.encode("utf-8", "surrogatepass")).hexdigest()


def call_label(name: str, args: Optional[dict]) -> str:
    """A short human-readable name for the call (the command for a shell call)."""
    args = args or {}
    cmd = args.get("command") if isinstance(args, dict) else None
    if isinstance(cmd, str) and cmd.strip():
        first = cmd.strip().splitlines()[0]
        label = f"{_base_name(name)}: {first}"
    else:
        try:
            label = f"{_base_name(name)} {json.dumps(args, sort_keys=True, default=str)}"
        except (TypeError, ValueError):
            label = _base_name(name)
    return label if len(label) <= _LABEL_MAX else label[:_LABEL_MAX - 1] + "…"


def note_text(label: str, calls: int, stale: int) -> str:
    return (
        f"[System: You have now made this exact tool call {calls} times in this turn "
        f"(`{label}`), and {stale} of those calls returned a result it had already "
        "returned. Running it again without changing what it depends on will not tell "
        "you anything new. Before calling it again, say what has changed since the last "
        "attempt that would make the result different.]"
    )


def warn_text(label: str, calls: int, stale: int) -> str:
    return (
        f"[System: Stop repeating `{label}`. It has run {calls} times in this turn and "
        f"{stale} of those runs repeated an earlier result. If it fails because of "
        "something outside your control (credentials, a service limit, missing data), "
        "that will not change by retrying: write down what you found, what blocks you "
        f"and what would unblock it, and finish. After {STOP_AT} repeated results the "
        "turn is ended for you and your work is recorded as failed.]"
    )


def stop_text(label: str, calls: int, stale: int) -> str:
    return (
        f"\n\n⚠️ Stopped this turn: `{label}` was run {calls} times and returned a "
        f"result it had already returned {stale} times, so further attempts were "
        "costing model calls without new information.\n\n"
    )


@dataclass
class _Sig:
    label: str
    calls: int = 0
    stale: int = 0
    seen: Set[str] = field(default_factory=set)
    noted: Set[int] = field(default_factory=set)


@dataclass
class RoundVerdict:
    notes: List[str] = field(default_factory=list)
    stop: Optional[Dict[str, Any]] = None


class RepeatedCallTracker:
    """Feed it every tool call of a turn, one iteration at a time."""

    def __init__(self, note_at: int = NOTE_AT, warn_at: int = WARN_AT,
                 stop_at: int = STOP_AT) -> None:
        self.note_at, self.warn_at, self.stop_at = note_at, warn_at, stop_at
        self._sigs: Dict[str, _Sig] = {}

    def observe(self, calls: Iterable[Tuple[str, Optional[dict], Any]]) -> RoundVerdict:
        """``calls``: (tool name, args, result) of one iteration."""
        out = RoundVerdict()
        for name, args, result in calls:
            if _base_name(name) in EXEMPT_TOOLS:
                continue
            key = call_key(name, args)
            sig = self._sigs.get(key)
            if sig is None:
                sig = self._sigs[key] = _Sig(label=call_label(name, args))
            sig.calls += 1
            fp = result_fingerprint(result)
            if fp in sig.seen:
                sig.stale += 1
            else:
                sig.seen.add(fp)
            if sig.stale >= self.stop_at:
                if out.stop is None:
                    out.stop = {"tool": _base_name(name), "label": sig.label,
                                "calls": sig.calls, "stale": sig.stale}
                continue
            for at, make in ((self.warn_at, warn_text), (self.note_at, note_text)):
                if sig.stale >= at and at not in sig.noted:
                    sig.noted.add(at)
                    if at == self.warn_at:
                        sig.noted.add(self.note_at)
                    out.notes.append(make(sig.label, sig.calls, sig.stale))
                    break
        return out

    def stats(self) -> Dict[str, Dict[str, int]]:
        return {s.label: {"calls": s.calls, "stale": s.stale} for s in self._sigs.values()}
