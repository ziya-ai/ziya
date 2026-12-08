"""
Cost of one conversation, including the Task Card runs anchored in it.

The Info tab asked the ledger for ``conversation_id = <chat id>`` and got
only the chat's own turns: task runs wrote their rows with
``conversation_id = run_id`` (the executor's stand-in id), so a
conversation whose only spend was a run read "no usage recorded".

Two joins close that gap, and both are used so old and new runs agree:

* Rows written since the fix carry the anchoring conversation's id (the
  executor puts the run's ``source_conversation_id`` into the usage
  attribution; see app/cost/meter.py), so a plain conversation filter now
  finds them.  They are told apart from chat turns by ``source == "task"``.
* The chat's TaskBinding file names every run launched from it, including
  runs whose rows predate the fix.  Each bound run is rolled up by
  ``run_id`` regardless of what its rows say for conversation.

Totals are summed from the chat group and the per-run groups, never from a
second conversation-wide query, so a run found by both joins is counted
once.

Child queries.  A conversation that called ``chat_spawn`` (a reporting
spawn, a deep or exhaustive research turn) started child conversations
whose turns are metered under the CHILD's id, so the parent's own figure
leaves them out.  ``children`` lists every spawned descendant (found by
``spawnedBy`` in the project's chat records) with its own cost and its
subtree's, and ``rollup`` is the parent plus all of them.  ``totals``
still means this conversation alone, so its meaning is unchanged for
existing readers.
"""
from __future__ import annotations

from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional

from app.utils.logging_utils import logger

# Run file -> (card_id, created_at, id, root id).  All four are fixed when
# the run is created, so a record is read once per process.
_run_heads: Dict[str, tuple] = {}
# Runs dir -> (dir mtime_ns, {card_id: [root run ids in launch order]}).
_card_roots: Dict[str, tuple] = {}


def _roots_by_card(storage: Any) -> Dict[str, List[str]]:
    """Per card, the root run id of each launch, oldest first.

    ``storage.list(card_id=...)`` answered this by decrypting and
    validating every run of the project, and ``_run_facts`` asked once per
    run of every conversation in a spawn tree (stall report of 2026-12-07:
    the Info panel's request was three children deep in that scan while
    the event loop waited for the GIL).  A new or removed run changes the
    directory's mtime, which is what the cached answer is checked against.
    """
    runs_dir = storage.runs_dir
    try:
        stamp = runs_dir.stat().st_mtime_ns
    except OSError:
        return {}
    hit = _card_roots.get(str(runs_dir))
    if hit is not None and hit[0] == stamp:
        return hit[1]
    heads = []
    for run_file in runs_dir.glob("*.json"):
        head = _run_heads.get(str(run_file))
        if head is None:
            data = storage._read_json(run_file)
            if not data or not data.get("id"):
                continue                # unreadable now; tried again next time
            head = (data.get("card_id"), data.get("created_at") or 0, data["id"],
                    data.get("root_run_id") or data["id"])
            _run_heads[str(run_file)] = head
        heads.append(head)
    by_card: Dict[str, List[str]] = {}
    for card_id, _created, _id, root in sorted(heads, key=lambda h: (h[1], h[2])):
        roots = by_card.setdefault(card_id, [])
        if root not in roots:
            roots.append(root)
    _card_roots[str(runs_dir)] = (stamp, by_card)
    return by_card

_SUM_KEYS = ("records", "estimate_records", "actual_records", "priced_records",
             "unknown_records", "partial_records")


def sum_groups(groups: Iterable[Dict[str, Any]], key: str = "__sum__") -> Dict[str, Any]:
    """Add rollup groups together with the same null-vs-zero rules the
    ledger uses: cost is None only when NO group could be priced."""
    out: Dict[str, Any] = {k: 0 for k in _SUM_KEYS}
    out.update({"key": key, "dims": {}, "estimate_dims": {}, "actual_dims": {},
                "provenance": {}, "unpriced_dims": set(), "first_ts": None, "last_ts": None})
    eff: Optional[float] = None
    lst: Optional[float] = None
    for g in groups:
        for k in _SUM_KEYS:
            out[k] += int(g.get(k, 0) or 0)
        for dk in ("dims", "estimate_dims", "actual_dims"):
            for dim, n in (g.get(dk) or {}).items():
                out[dk][dim] = out[dk].get(dim, 0) + int(n or 0)
        for p, n in (g.get("provenance") or {}).items():
            out["provenance"][p] = out["provenance"].get(p, 0) + int(n or 0)
        out["unpriced_dims"].update(g.get("unpriced_dims") or [])
        if g.get("effective_cost") is not None:
            eff = (eff or 0.0) + float(g["effective_cost"])
        if g.get("list_cost") is not None:
            lst = (lst or 0.0) + float(g["list_cost"])
        for bound, pick in (("first_ts", min), ("last_ts", max)):
            v = g.get(bound)
            if v is not None:
                out[bound] = v if out[bound] is None else pick(out[bound], v)
    out["effective_cost"] = round(eff, 6) if eff is not None else None
    out["list_cost"] = round(lst, 6) if lst is not None else None
    out["unpriced_dims"] = sorted(out["unpriced_dims"])
    out["has_estimates"] = out["estimate_records"] > 0
    out["is_partial"] = out["partial_records"] > 0 or out["unknown_records"] > 0
    return out


def _bound_run_ids(project_dir: Optional[Path], conversation_id: str) -> List[str]:
    if not project_dir:
        return []
    try:
        from app.storage.task_bindings import TaskBindingStorage
        ids = [b.run_id for b in TaskBindingStorage(project_dir).list_for_chat(conversation_id)
               if b.run_id]
    except Exception as e:  # noqa: BLE001 - a missing bindings file is not an error
        logger.debug("conversation_cost: bindings unavailable: %s", e)
        return []
    seen: List[str] = []
    for rid in ids:
        if rid not in seen:
            seen.append(rid)
    return seen


def _run_facts(project_dir: Optional[Path], run_id: str) -> Dict[str, Any]:
    """Status, card name and launch ordinal for one run; empty on failure."""
    facts: Dict[str, Any] = {"run_id": run_id}
    if not project_dir:
        return facts
    try:
        from app.storage.task_runs import TaskRunStorage
        storage = TaskRunStorage(project_dir)
        run = storage.get(run_id)
        if not run:
            facts["missing"] = True
            return facts
        facts.update({
            "card_id": run.card_id, "status": run.status, "attempt": run.attempt,
            "started_at": run.started_at, "completed_at": run.completed_at,
            "wall_ms": (int((run.completed_at or 0) - run.started_at)
                        if run.started_at and run.completed_at else None),
        })
        # The Nth launch of this card, counting attempt lineages once, so
        # the Info tab can say "run #3" instead of showing a hex id.
        roots = _roots_by_card(storage).get(run.card_id, [])
        mine = run.root_run_id or run.id
        facts["ordinal"] = roots.index(mine) + 1 if mine in roots else None
        try:
            from app.storage.task_cards import TaskCardStorage
            card = TaskCardStorage(project_dir).get(run.card_id)
            snap = run.card_snapshot or {}
            facts["card_name"] = (card.name if card else None) or snap.get("name") or run.card_id
        except Exception:  # noqa: BLE001
            facts["card_name"] = (run.card_snapshot or {}).get("name") or run.card_id
    except Exception as e:  # noqa: BLE001
        logger.debug("conversation_cost: run facts failed for %s: %s", run_id, e)
    return facts


def _spawn_index(project_dir: Optional[Path]) -> Dict[str, List[Dict[str, Any]]]:
    """parent id -> [{id, title, createdAt}] for every chat that
    ``chat_spawn`` started (``spawnedBy``).  Forks and handoffs are not
    children here: the user started those, and their spend is their own."""
    if not project_dir:
        return {}
    try:
        from app.storage.chats import ChatStorage
        summaries = ChatStorage(Path(project_dir)).list_summaries()
    except Exception as e:  # noqa: BLE001 - no chats dir means no children
        logger.debug("conversation_cost: chat summaries unavailable: %s", e)
        return {}
    index: Dict[str, List[Dict[str, Any]]] = {}
    for s in summaries:
        parent = getattr(s, "spawnedBy", None)
        if parent:
            index.setdefault(parent, []).append(
                {"id": s.id, "title": s.title or "", "createdAt": s.createdAt or 0})
    for kids in index.values():
        kids.sort(key=lambda k: (k["createdAt"], k["id"]))
    return index


def _with_children(report: Dict[str, Any], project_dir: Optional[Path],
                   ledger: Any) -> Dict[str, Any]:
    """Add ``children`` and ``rollup`` to a single-conversation report.

    ``children`` is every spawned descendant, depth-first, each with its own
    ``cost`` (its chat turns plus its runs) and ``subtree`` (that plus all
    of its descendants).  ``rollup`` is this conversation's ``totals`` plus
    every descendant's ``cost``, with ``models`` merged the same way.
    ``totals`` keeps meaning this conversation alone.  A run is counted at
    the first conversation that reaches it, and a cycle in ``spawnedBy``
    (a hand-edited record) visits each conversation once."""
    index = _spawn_index(project_dir)
    seen_convs = {report["conversation_id"]}
    seen_runs = {r["run_id"] for r in report["runs"]}
    children: List[Dict[str, Any]] = []

    def walk(parent_id: str, depth: int) -> List[Dict[str, Any]]:
        """Visit parent_id's children; return the cost groups of the whole
        subtree below parent_id (for the parent's ``subtree``)."""
        below: List[Dict[str, Any]] = []
        if depth > 64:
            return below
        for kid in index.get(parent_id, []):
            if kid["id"] in seen_convs:
                continue
            seen_convs.add(kid["id"])
            own = _own_cost(kid["id"], project_dir, ledger, skip_runs=seen_runs)
            seen_runs.update(r["run_id"] for r in own["runs"])
            entry = {"conversation_id": kid["id"], "title": kid["title"],
                     "parent_id": parent_id, "depth": depth,
                     "runs": len(own["runs"]), "cost": own["totals"],
                     "_model_parts": own["_model_parts"]}
            children.append(entry)
            sub = walk(kid["id"], depth + 1)
            entry["subtree"] = sum_groups([own["totals"]] + sub, key=kid["id"])
            below.append(own["totals"])
            below.extend(sub)
        return below

    walk(report["conversation_id"], 1)

    model_parts = list(report.pop("_model_parts"))
    for c in children:
        model_parts.extend(c.pop("_model_parts"))
    report["children"] = children
    report["rollup"] = {
        "totals": sum_groups([report["totals"]] + [c["cost"] for c in children],
                             key="__rollup__"),
        "models": _merge_models(model_parts),
        "conversations": 1 + len(children),
    }
    return report


def _merge_models(parts: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    by_model: Dict[str, List[Dict[str, Any]]] = {}
    for g in parts:
        by_model.setdefault(g["key"], []).append(g)
    models: List[Dict[str, Any]] = []
    for key, grp in by_model.items():
        merged = sum_groups(grp, key=key)
        merged["provider"] = next((p.get("provider") for p in grp if p.get("provider")), None)
        models.append(merged)
    models.sort(key=lambda g: (g["effective_cost"] is None, -(g["effective_cost"] or 0.0), g["key"]))
    return models


def conversation_cost(conversation_id: str, *, project_dir: Optional[Path] = None,
                      ledger: Any = None, include_children: bool = True) -> Dict[str, Any]:
    """``{conversation_id, chat, runs: [...], models: [...], totals,
    children: [...], rollup}`` — see module doc.

    ``chat`` is the rollup of this conversation's own turns (every source
    but ``task``); each ``runs`` entry is one Task Card run with its facts
    and a ``cost`` group; ``totals`` is the sum of chat and runs; ``models``
    is the rows behind ``totals`` grouped by ``provider/model_id``.

    ``children`` and ``rollup`` (see :func:`_with_children`) add the
    conversations ``chat_spawn`` started from this one, at every depth.
    They need ``project_dir`` (the chat records live there); without it
    ``children`` is empty and ``rollup`` equals ``totals``.
    """
    if ledger is None:
        from app.storage.usage_ledger import get_ledger
        ledger = get_ledger()
    report = _own_cost(conversation_id, project_dir, ledger)
    if include_children:
        return _with_children(report, project_dir, ledger)
    report.pop("_model_parts")
    return report


def _own_cost(conversation_id: str, project_dir: Optional[Path], ledger: Any,
              skip_runs: Iterable[str] = ()) -> Dict[str, Any]:
    """One conversation's chat turns and runs, without descendants.
    ``skip_runs`` are runs already counted elsewhere in a rollup.  The
    returned ``_model_parts`` (by-model groups behind ``totals``) is
    internal and removed before the report leaves this module."""
    skip = set(skip_runs)
    by_source = ledger.rollup(by="source", conversation_id=conversation_id)
    chat = sum_groups([g for g in by_source.get("groups", []) if g["key"] != "task"], key="chat")

    run_ids: List[str] = []
    # Runs whose rows name this conversation (post-fix), then bound runs
    # (covers pre-fix rows).  Order: first seen.
    for rec in ledger.query(conversation_id=conversation_id, source="task"):
        if rec.run_id and rec.run_id not in run_ids and rec.run_id not in skip:
            run_ids.append(rec.run_id)
    for rid in _bound_run_ids(project_dir, conversation_id):
        if rid not in run_ids and rid not in skip:
            run_ids.append(rid)

    runs: List[Dict[str, Any]] = []
    for rid in run_ids:
        facts = _run_facts(project_dir, rid)
        facts["cost"] = ledger.rollup(by="status", run_id=rid).get("totals")
        runs.append(facts)
    runs.sort(key=lambda r: (r.get("started_at") or 0, r["run_id"]))

    totals = sum_groups([chat] + [r["cost"] for r in runs if r.get("cost")], key="__total__")

    # The same rows as ``totals``, grouped by the model that answered each
    # call: a conversation that changed models prices each turn at its own
    # rate, and one total beside the current model's name hides that.  Built
    # from the same two joins (chat sources, then each run by run_id) so a
    # row is counted once and the groups add up to ``totals``.
    model_rollups = [
        ledger.rollup(by="model", conversation_id=conversation_id, source=g["key"])
        for g in by_source.get("groups", []) if g["key"] != "task"
    ] + [ledger.rollup(by="model", run_id=rid) for rid in run_ids]
    model_parts = [g for rollup in model_rollups for g in rollup.get("groups", [])]

    return {
        "conversation_id": conversation_id,
        "chat": chat,
        "runs": runs,
        "models": _merge_models(model_parts),
        "totals": totals,
        "catalog_version": by_source.get("catalog_version"),
        "plan": by_source.get("plan"),
        "_model_parts": model_parts,
    }
