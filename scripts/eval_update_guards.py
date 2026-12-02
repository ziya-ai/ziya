"""Counterfactual evaluation of deterministic guards on comparator UPDATEs.

A guard such as "refuse when the new text is under 80% of the old length" is
a pure function of (old text, new text, layers, cosine), so it needs no arm
of its own: take UPDATE events that a blind judge has already labelled good
or destructive, and count what each guard would have blocked.  Paired by
construction -- every guard is scored on the same events.

Sources (any number of each):
  --sim DIR    a lifecycle-sim arm judged by judge_comparator_ab.py
               (DIR/comparator_verdicts.jsonl; UPDATE rows; outcome
               DATA_LOSS = destructive, ok = good, pointless = paraphrase)
  --live DIR   a copy of a live memory dir judged by judge_memory_updates.py
               (DIR/updates.jsonl + update_verdicts.jsonl + memories.json;
               distinct_facts_merged|unrelated = destructive,
               correction|refinement = good, paraphrase = pointless)

For each guard: destructive UPDATEs blocked (benefit) and good UPDATEs
blocked (cost; a blocked UPDATE becomes a near-duplicate ADD, recoverable).
Writes <first dir>/update_guard_eval.md and update_guard_events.jsonl.

Usage:
    python scripts/eval_update_guards.py --sim /tmp/guard_armA --live /tmp/live_mem_1118
"""
import argparse
import json
import os
import sys
from pathlib import Path
from typing import Any, Callable, Dict, List

_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(_ROOT))
os.environ.setdefault("ZIYA_USER_CODEBASE_DIR", str(_ROOT))
os.environ.setdefault("ZIYA_LOAD_INTERNAL_PLUGINS", "1")

RATIOS = (0.6, 0.7, 0.8, 0.9)
COSINES = (0.65, 0.70, 0.75)


def event(source, old, new, old_layer, new_layer, cos, label) -> Dict[str, Any]:
    return {"source": source, "old_layer": old_layer, "new_layer": new_layer,
            "cos": cos, "ratio": round(len(new) / max(1, len(old)), 3),
            "cross_layer": bool(old_layer and new_layer and old_layer != new_layer),
            "label": label, "old": old, "new": new}


def load_sim(d: Path) -> List[Dict[str, Any]]:
    out = []
    for line in (d / "comparator_verdicts.jsonl").read_text().splitlines():
        if not line.strip():
            continue
        r = json.loads(line)
        if r.get("action") != "UPDATE":
            continue
        label = {"DATA_LOSS": "destructive", "ok": "good"}.get(r.get("outcome"), "pointless")
        out.append(event(f"sim:{d.name}", r["existing"], r["candidate"],
                         r.get("existing_layer"), r.get("candidate_layer"),
                         r.get("similarity"), label))
    return out


def load_live(d: Path) -> List[Dict[str, Any]]:
    from app.storage.memory import MemoryStorage
    by = {r["id"]: r for r in MemoryStorage(memory_dir=d)._load_memories()}
    verdicts = {json.loads(l)["event_id"]: json.loads(l)["verdict"]
                for l in (d / "update_verdicts.jsonl").read_text().splitlines() if l.strip()}
    out = []
    for line in (d / "updates.jsonl").read_text().splitlines():
        if not line.strip():
            continue
        e = json.loads(line)
        v = verdicts.get(f"{e['memory_id']}:{e['superseded_id']}")
        old = by.get(e["superseded_id"])
        if v is None or old is None:
            continue
        # The live id's CURRENT text is the new text only for the last UPDATE
        # of that id; an earlier UPDATE's new text is the old text of the next
        # one (the archived row it produced).
        later = [x for x in by.values()
                 if (x.get("relations") or {}).get("superseded_by") == [e["memory_id"]]
                 and x.get("status") == "archived"]
        new_row = by.get(e["memory_id"])
        new_text = new_row["content"] if new_row else ""
        for x in later:
            import hashlib
            if hashlib.sha256(x["content"].encode()).hexdigest()[:16] == e.get("new_hash"):
                new_text = x["content"]
        label = ("destructive" if v in ("distinct_facts_merged", "unrelated")
                 else "good" if v in ("correction", "refinement") else "pointless")
        out.append(event(f"live:{d.name}", old["content"], new_text,
                         e.get("old_layer"), e.get("candidate_layer"),
                         e.get("top_similarity"), label))
    return out


def guards() -> Dict[str, Callable[[Dict[str, Any]], bool]]:
    g: Dict[str, Callable[[Dict[str, Any]], bool]] = {"cross_layer": lambda e: e["cross_layer"]}
    for r in RATIOS:
        g[f"ratio<{r}"] = lambda e, r=r: e["ratio"] < r
    for c in COSINES:
        g[f"cos<{c}"] = lambda e, c=c: e["cos"] is not None and e["cos"] < c
    for r in RATIOS:
        g[f"cross_layer OR ratio<{r}"] = lambda e, r=r: e["cross_layer"] or e["ratio"] < r
    return g


def table(events: List[Dict[str, Any]], title: str) -> List[str]:
    bad = [e for e in events if e["label"] == "destructive"]
    good = [e for e in events if e["label"] == "good"]
    lines = [f"## {title}", "",
             f"{len(events)} UPDATEs: {len(bad)} destructive, {len(good)} good, "
             f"{len(events) - len(bad) - len(good)} pointless.", "",
             "| guard | destructive blocked | good blocked | destructive left through |",
             "|---|---|---|---|"]
    for name, fn in guards().items():
        b = sum(1 for e in bad if fn(e))
        g = sum(1 for e in good if fn(e))
        lines.append(f"| {name} | {b}/{len(bad)} | {g}/{len(good)} | {len(bad) - b} |")
    return lines + [""]


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--sim", action="append", default=[])
    ap.add_argument("--live", action="append", default=[])
    args = ap.parse_args()
    if args.live:
        from app.plugins import initialize
        initialize()
    events: List[Dict[str, Any]] = []
    for d in args.sim:
        events += load_sim(Path(d).expanduser())
    for d in args.live:
        events += load_live(Path(d).expanduser())
    if not events:
        print("no judged UPDATE events", file=sys.stderr)
        return 1
    lines = ["# UPDATE guard evaluation (counterfactual, paired)", ""]
    for src in sorted({e["source"] for e in events}):
        lines += table([e for e in events if e["source"] == src], src)
    lines += table(events, "all sources pooled")
    lines += table([e for e in events if not e["cross_layer"]],
                   "same-layer only (what remains once cross-layer is refused)")
    first = Path((args.sim + args.live)[0]).expanduser()
    (first / "update_guard_eval.md").write_text("\n".join(lines) + "\n")
    (first / "update_guard_events.jsonl").write_text(
        "".join(json.dumps({k: v for k, v in e.items() if k not in ("old", "new")}) + "\n"
                for e in events))
    print("\n".join(lines))
    return 0


if __name__ == "__main__":
    sys.exit(main())
