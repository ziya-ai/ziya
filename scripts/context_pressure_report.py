#!/usr/bin/env python3
"""Summarise how full conversations get, from Ziya's context snapshots.

Run on the machine whose conversations are to be measured:

    python3 context_pressure_report.py                 # reads ~/.ziya (or $ZIYA_HOME)
    python3 context_pressure_report.py --home /path/to/.ziya --out report.json

Standard library only; the file can be copied to a machine on its own.
Read-only.  Reads ``<home>/debug/context_snapshots/*.json``, one file at a
time (one file per conversation, a few hundred kB at most).

What the snapshots hold: one record per provider call, with token counts,
the model's limit, character counts and, for a refused call, the provider's
error line.  They hold no prompt, file or reply text and are not encrypted.
Refused calls are always recorded.  Accepted calls are recorded only while
"Detailed capture" is on (Conversation info > Submitted context), so a
machine where it was off reports refusals and nothing else; the report says
which it was.

What the report holds: counts and percentages only.  No conversation id,
title, path or error text is written.

Sections of the JSON:

  meta        files read, date range, whether accepted calls were recorded
  weekly      per week: calls, conversations, refusals, and accepted calls
              by model limit, position in the turn and fill band
  peaks       per week: conversations by the highest fill they reached
  trim        per week: for each turn that started after a call at 65% or
              more, how full the previous call was and how full the new
              turn started (what folding, muting and file changes between
              turns took off)
  refusals    one row per refused call: size, limit, overshoot, where in
              the turn, system/conversation characters, what came next
"""
from __future__ import annotations

import argparse
import glob
import json
import os
import re
import statistics
import sys
import time
from collections import Counter, defaultdict
from datetime import datetime, timedelta
from typing import Any, Dict, List, Optional

REJECT_RE = re.compile(r"(\d[\d,]*)\s*tokens?\s*>\s*(\d[\d,]*)")
OVERFLOW_WORDS = ("too long", "too large", "maximum context", "context window",
                  "context limit", "context length")
# Lower edge (percent of the limit) and label, highest first.
BANDS = ((100, ">=100"), (95, "95-100"), (90, "90-95"), (85, "85-90"),
         (80, "80-85"), (65, "65-80"), (0, "<65"))
BAND_LABELS = [label for _, label in BANDS]
# A refused call counts as mid-turn when the same conversation had a call
# this recently.  The wrapper that records refusals does not know the
# executor's iteration, so timing is the only signal.
MID_TURN_GAP_S = 600


def band(pct: float) -> str:
    for edge, label in BANDS:
        if pct >= edge:
            return label
    return BAND_LABELS[-1]


def week_of(ts: float) -> str:
    day = datetime.fromtimestamp(ts).date()
    return (day - timedelta(days=day.weekday())).isoformat()


def read_entries(doc: Dict[str, Any]) -> List[Dict[str, Any]]:
    """The calls of one snapshot file, oldest first, reduced to numbers."""
    rows = doc.get("iterations")
    if not isinstance(rows, list):
        rows = [e for r in (doc.get("requests") or []) if isinstance(r, dict)
                for e in (r.get("iterations") or [])]
    out: List[Dict[str, Any]] = []
    for e in rows:
        if not isinstance(e, dict) or not isinstance(e.get("timestamp"), (int, float)):
            continue
        failed = bool(e.get("is_failure"))
        tokens, limit = e.get("total_input_tokens"), e.get("effective_limit")
        counted = not e.get("is_estimated")
        overflow = False
        if failed:
            note = str(e.get("note") or "")
            m = REJECT_RE.search(note)
            if m:        # the provider's own count and limit
                tokens = int(m.group(1).replace(",", ""))
                limit = int(m.group(2).replace(",", ""))
                counted = True
            overflow = bool(m) or any(w in note.lower() for w in OVERFLOW_WORDS)
        ok = isinstance(tokens, (int, float)) and isinstance(limit, (int, float)) and limit > 0
        out.append({
            "ts": float(e["timestamp"]), "seq": e.get("seq") or 0,
            "iteration": e.get("iteration") or 0, "failed": failed, "overflow": overflow,
            "tokens": int(tokens) if ok else None, "limit": int(limit) if ok else None,
            "pct": round(100.0 * tokens / limit, 1) if ok else None, "counted": counted,
            "system_chars": e.get("system_chars"), "conversation_chars": e.get("conversation_chars"),
            "messages": e.get("message_count"),
        })
    out.sort(key=lambda r: (r["ts"], r["seq"]))
    return out


def _median(values: List[float]) -> Optional[float]:
    return round(statistics.median(values), 1) if values else None


def summarize(home: str, since_ts: float = 0.0) -> Dict[str, Any]:
    snap_dir = os.path.join(home, "debug", "context_snapshots")
    paths = sorted(glob.glob(os.path.join(snap_dir, "*.json")))
    weeks: Dict[str, Dict[str, Any]] = defaultdict(lambda: {
        "calls": 0, "conversations": set(), "refused": 0,
        "accepted": defaultdict(lambda: defaultdict(Counter))})
    peaks: Dict[str, Counter] = defaultdict(Counter)
    trims: Dict[str, Dict[str, List[Any]]] = defaultdict(lambda: defaultdict(list))
    refusals: List[Dict[str, Any]] = []
    unreadable = other_failures = accepted_total = 0
    first = last = None

    for n, path in enumerate(paths):
        try:
            with open(path, "r", encoding="utf-8") as fh:
                doc = json.load(fh)
        except (OSError, ValueError):
            unreadable += 1
            continue
        if not isinstance(doc, dict):
            unreadable += 1
            continue
        rows = [r for r in read_entries(doc) if r["ts"] >= since_ts]
        if not rows:
            continue
        peak, peak_ts = None, None
        prev: Optional[Dict[str, Any]] = None          # previous call of any kind
        prev_ok: Optional[Dict[str, Any]] = None       # previous accepted call
        for i, r in enumerate(rows):
            wk = weeks[week_of(r["ts"])]
            wk["calls"] += 1
            wk["conversations"].add(n)
            first = r["ts"] if first is None else min(first, r["ts"])
            last = r["ts"] if last is None else max(last, r["ts"])
            if r["failed"]:
                if not r["overflow"]:
                    other_failures += 1
                else:
                    wk["refused"] += 1
                    recent = prev is not None and r["ts"] - prev["ts"] <= MID_TURN_GAP_S
                    position = ("retry" if recent and prev["failed"] else
                                "mid_turn" if recent else "turn_start")
                    after = next((x for x in rows[i + 1:] if not x["failed"]), None)
                    # One conversation id can carry two interleaved streams
                    # of calls (seen: iterations 25 and 61 alternating), so
                    # "the call before" may belong to the other one.  The
                    # same stream's previous call has nearly the same
                    # message count.
                    same = next((x for x in reversed(rows[:i]) if not x["failed"]
                                 and r["ts"] - x["ts"] <= MID_TURN_GAP_S
                                 and isinstance(x["messages"], int) and isinstance(r["messages"], int)
                                 and 0 <= r["messages"] - x["messages"] <= 4), None)
                    refusals.append({
                        "week": week_of(r["ts"]), "limit": r["limit"], "tokens": r["tokens"],
                        "provider_counted": r["counted"],
                        "over": (r["tokens"] - r["limit"]) if r["limit"] else None,
                        "position": position,
                        "system_chars": r["system_chars"],
                        "conversation_chars": r["conversation_chars"],
                        "messages": r["messages"],
                        "previous_accepted_pct": prev_ok["pct"] if prev_ok else None,
                        "previous_same_stream_pct": same["pct"] if same else None,
                        "previous_same_stream_added_chars": (
                            r["conversation_chars"] - same["conversation_chars"]
                            if same and isinstance(r["conversation_chars"], (int, float))
                            and isinstance(same["conversation_chars"], (int, float)) else None),
                        "next_accepted_pct": after["pct"] if after else None,
                        "seconds_to_next_accepted": (round(after["ts"] - r["ts"]) if after else None),
                        "calls_after": len(rows) - i - 1,
                    })
            elif r["pct"] is not None:
                accepted_total += 1
                position = "turn_start" if r["iteration"] == 0 else "mid_turn"
                wk["accepted"][str(r["limit"])][position][band(r["pct"])] += 1
                if peak is None or r["pct"] > peak:
                    peak, peak_ts = r["pct"], r["ts"]
                if (position == "turn_start" and prev_ok is not None
                        and prev_ok["limit"] == r["limit"] and prev_ok["pct"] >= 65):
                    a, b = prev_ok["conversation_chars"], r["conversation_chars"]
                    shrank = isinstance(a, (int, float)) and isinstance(b, (int, float)) and b < a
                    trims[week_of(r["ts"])][band(prev_ok["pct"])].append(
                        (prev_ok["pct"], r["pct"], shrank))
                prev_ok = r
            prev = r
        if peak is not None:
            peaks[week_of(peak_ts)][band(peak)] += 1

    capture = None
    try:
        with open(os.path.join(home, "debug", "context_debug_config.json"), encoding="utf-8") as fh:
            capture = bool(json.load(fh).get("enabled"))
    except (OSError, ValueError, AttributeError):
        pass

    def iso(ts: Optional[float]) -> Optional[str]:
        return datetime.fromtimestamp(ts).strftime("%Y-%m-%d") if ts else None

    return {
        "meta": {
            "generated": datetime.now().strftime("%Y-%m-%d %H:%M"),
            "snapshot_files": len(paths), "unreadable_files": unreadable,
            "first_call": iso(first), "last_call": iso(last),
            "accepted_calls": accepted_total, "refused_calls": len(refusals),
            "failures_not_overflow": other_failures,
            "detailed_capture_now": capture,
            "accepted_calls_recorded": accepted_total > 0,
            "bands": BAND_LABELS, "mid_turn_gap_s": MID_TURN_GAP_S,
        },
        "weekly": [{
            "week": w, "calls": v["calls"], "conversations": len(v["conversations"]),
            "refused": v["refused"],
            "accepted": {lim: {pos: dict(c) for pos, c in by_pos.items()}
                         for lim, by_pos in v["accepted"].items()},
        } for w, v in sorted(weeks.items())],
        "peaks": [{"week": w, "conversations": dict(c)} for w, c in sorted(peaks.items())],
        "trim": [{
            "week": w, "previous_call_band": b, "turns": len(rows),
            "median_previous_pct": _median([p for p, _, _ in rows]),
            "median_start_pct": _median([s for _, s, _ in rows]),
            "started_10_points_lower": sum(1 for p, s, _ in rows if p - s >= 10),
            "started_at_85_or_more": sum(1 for _, s, _ in rows if s >= 85),
            "conversation_text_shrank": sum(1 for _, _, k in rows if k),
        } for w, by_band in sorted(trims.items())
          for b, rows in sorted(by_band.items(), key=lambda kv: BAND_LABELS.index(kv[0]))],
        "refusals": refusals,
    }


def _high(counter: Dict[str, int], labels: List[str]) -> int:
    return sum(counter.get(label, 0) for label in labels)


def render(report: Dict[str, Any]) -> str:
    m = report["meta"]
    ge85, ge65 = BAND_LABELS[:4], BAND_LABELS[:6]
    lines = [
        f"Snapshot files: {m['snapshot_files']} ({m['unreadable_files']} unreadable), "
        f"calls from {m['first_call']} to {m['last_call']}",
        f"Accepted calls: {m['accepted_calls']}   refused (overflow): {m['refused_calls']}   "
        f"other failures: {m['failures_not_overflow']}",
    ]
    if not m["accepted_calls_recorded"]:
        lines.append("No accepted calls on record: detailed capture was off. Only the "
                     "refusals below can be reported. Turn it on (Conversation info > "
                     "Submitted context) to record fill levels from now on.")
    lines += ["", "Per week, accepted calls at 65%+ of the limit, and of those the share at 85%+:",
              f"{'week':<12}{'calls':>8}{'convs':>7}{'refused':>9}"
              f"{'mid 65+':>9}{'mid 85+':>9}{'share':>7}{'start 65+':>11}{'start 85+':>11}{'share':>7}"]
    for w in report["weekly"]:
        mid, start = Counter(), Counter()
        for by_pos in w["accepted"].values():
            mid.update(by_pos.get("mid_turn", {}))
            start.update(by_pos.get("turn_start", {}))
        m65, m85, s65, s85 = _high(mid, ge65), _high(mid, ge85), _high(start, ge65), _high(start, ge85)
        share = lambda a, b: f"{100 * a // b}%" if b else "-"          # noqa: E731
        lines.append(f"{w['week']:<12}{w['calls']:>8}{w['conversations']:>7}{w['refused']:>9}"
                     f"{m65:>9}{m85:>9}{share(m85, m65):>7}{s65:>11}{s85:>11}{share(s85, s65):>7}")
    if report["trim"]:
        lines += ["", "Turns that started after a call at 65%+ (what came off between turns):",
                  f"{'week':<12}{'prev band':>10}{'turns':>7}{'prev med':>10}{'start med':>11}"
                  f"{'-10pts':>8}{'start 85+':>11}"]
        for t in report["trim"]:
            lines.append(f"{t['week']:<12}{t['previous_call_band']:>10}{t['turns']:>7}"
                         f"{t['median_previous_pct']:>10}{t['median_start_pct']:>11}"
                         f"{t['started_10_points_lower']:>8}{t['started_at_85_or_more']:>11}")
    refusals = report["refusals"]
    if refusals:
        lines += ["", "Refusals by position in the turn:"]
        for pos in ("mid_turn", "turn_start", "retry"):
            rows = [r for r in refusals if r["position"] == pos]
            overs = [r["over"] for r in rows if r["over"] is not None]
            lines.append(f"  {pos:<11}{len(rows):>5}   median over {_median(overs)}   "
                         f"20k or less over: {sum(1 for o in overs if o <= 20000)}   "
                         f"nothing after: {sum(1 for r in rows if not r['calls_after'])}")
    return "\n".join(lines)


def main(argv: Optional[List[str]] = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--home", default=os.environ.get("ZIYA_HOME") or os.path.expanduser("~/.ziya"),
                    help="Ziya home directory (default: $ZIYA_HOME or ~/.ziya)")
    ap.add_argument("--out", default="ziya_context_pressure_report.json",
                    help="where to write the JSON report")
    ap.add_argument("--since-days", type=float, default=0,
                    help="only calls from the last N days (default: all)")
    args = ap.parse_args(argv)
    snap_dir = os.path.join(args.home, "debug", "context_snapshots")
    if not os.path.isdir(snap_dir):
        print(f"No snapshot directory at {snap_dir}", file=sys.stderr)
        return 2
    since = time.time() - args.since_days * 86400 if args.since_days > 0 else 0.0
    report = summarize(args.home, since)
    with open(args.out, "w", encoding="utf-8") as fh:
        json.dump(report, fh, indent=1)
    print(render(report))
    print(f"\nWrote {args.out}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
