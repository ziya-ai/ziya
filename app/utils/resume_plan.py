"""How a finished or held Task Card run is continued: the resume plan.

Moved out of the resume-from-block endpoint (app/api/task_runs.py) so that
the scheduler resumes a scheduled fire held part-way with the plan a person
gets from that endpoint (app/agents/task_scheduler._resume_part_way).
Blocks ahead of the resume point replay their recorded artifacts, the
finished branches of a parallel and the passed iterations of a loop are
banked, and a chain of resumes keeps what it inherited.  A second copy of
this in the scheduler would drift; the comments below record regressions of
exactly that kind.
"""
from typing import Any, Dict, List, Optional

from ..models.task_run import IterationSummary
from .logging_utils import logger


class ResumePlanError(Exception):
    """The run cannot be resumed at that block.  ``status_code`` is what the
    endpoint answers with (404 unknown block, 422 cannot be honoured)."""

    def __init__(self, status_code: int, detail: Any):
        super().__init__(str(detail))
        self.status_code, self.detail = status_code, detail


def plan_resume(run: Any, storage: Any, block_id: str, mode: str = "retry") -> Dict[str, Any]:
    """Keyword arguments for ``app.api.task_cards._launch_run_for_card``,
    all but ``project_id``, that resume ``run`` at ``block_id``.

    ``mode`` is the endpoint's: ``retry`` re-executes ``block_id``,
    ``continue`` starts after it, ``rerun`` re-executes it and runs every
    parallel branch again.  Reads iteration artifacts from ``storage``
    (``TaskRunStorage``; blocking).  Raises ResumePlanError.
    """
    run_id = run.id
    snapshot = run.card_snapshot or {}
    root = snapshot.get("root")
    if not root:
        # Pre-snapshot runs cannot be resumed safely: the live card's
        # block ids may no longer match this run's block_states.
        raise ResumePlanError(
            status_code=422,
            detail="Run has no card_snapshot; it predates resume support.",
        )

    from ..utils.resume_targets import (
        banked_parallel_children, find_resume_target,
        is_cancelled_sibling_artifact, locate_block,
        outermost_parallel_ancestor, parallel_replay_indices,
        resolve_resume_point, resume_call_chain, serial_replay_prefix,
    )
    # ``call_snapshots`` is required, not enrichment: a Call runs its target
    # inline, so a run held inside a called card records a
    # ``held_at_block_id`` naming a CALLEE block — an id present in no tree
    # this endpoint otherwise sees.  Without it every such request 404'd,
    # leaving Restart as the only offered recovery for a multi-phase study.
    _calls = run.call_snapshots or {}
    # A target inside a parallel is never resumed AT: the gate's single
    # skip flag would replay the branches ordered before it and re-run
    # those after it, by body order rather than by what each finished.
    # It resumes the outermost enclosing parallel instead, whose finished
    # branches are banked below.  ``continue`` past a branch therefore
    # means "accept that branch" (bank it too), not "skip its siblings".
    resolve_id = block_id
    resolve_mode = "retry" if mode == "rerun" else mode
    accepted: set = set()
    _owner, _ = locate_block(root, _calls, block_id)
    if _owner is not None:
        _norm = find_resume_target(_owner, block_id) or block_id
        _outer = outermost_parallel_ancestor(_owner, _norm)
        if _outer:
            if mode == "continue":
                accepted.add(_norm)
            resolve_id, resolve_mode = _outer, "retry"
    resume_point, user_target, err = resolve_resume_point(
        root, resolve_id, resolve_mode, call_snapshots=_calls,
    )
    if err and user_target is None:
        # Unknown block id.
        raise ResumePlanError(status_code=404, detail=err)
    if user_target and user_target != block_id:
        logger.info(
            f"resume-from: normalized {block_id} -> {user_target} "
            f"(run {run_id[:8]}, mode={mode})"
        )
    if err:
        # Known block, but the request cannot be honoured — e.g.
        # continuing past the last block would launch a run that replays
        # everything and executes nothing, which looks like a successful
        # resume that did nothing.
        raise ResumePlanError(
            status_code=422, detail=err,
        )

    from ..models.task_card import Block
    try:
        root_block = Block(**root)
    except Exception as e:
        raise ResumePlanError(
            status_code=422, detail=f"Card snapshot is not loadable: {e}",
        )

    # Prior deck state: every block that completed in the source run.
    # Blocks with no artifact never completed, so there is nothing to
    # replay and the resume gate substitutes a marker.
    resume_artifacts = {
        bid: st.artifact
        for bid, st in (run.block_states or {}).items()
        if st.artifact is not None
    }
    # Finished branches of every parallel the resume point contains replay
    # rather than re-run.  ``rerun`` is the explicit opt-out: it executes
    # every branch again.
    banked_ids: set = set(accepted)
    if mode != "rerun":
        _rp_tree, _ = locate_block(root, _calls, resume_point)
        if _rp_tree is not None:
            banked_ids |= banked_parallel_children(
                _rp_tree, resume_point, run.block_states or {})

    # Banked iterations of the loop at the resume point.  This is what
    # makes resuming a long loop worth doing at all: a 20-agent audit
    # that lost one subagent to an expired credential re-runs one, not
    # twenty, and a 25-iteration serial campaign held at 22 re-runs three.
    # Read here, at launch, rather than during execution — the source run
    # may be deleted while the new one is still going.
    #
    # Retry only: a ``continue`` resumes AFTER the loop, so the loop replays
    # as a block and its iterations are never re-planned.
    fanout_artifacts: Dict[int, Any] = {}
    fanout_summaries: List[IterationSummary] = []
    # Mid-loop start index, for a SERIAL loop only.  A parallel fan-out
    # banks an index SET and leaves this None, because ``previous=None``
    # there means an index carries no ordering to resume into.
    serial_start: Optional[int] = None
    _st = (run.block_states or {}).get(resume_point)
    if mode == "retry" and _st is not None:
        # Highest attempt per iteration (a rerun_missing re-run appends a
        # second record for the same index; see app/utils/iteration_attempts).
        from ..utils.iteration_attempts import latest_attempts
        _latest = latest_attempts(_st.iteration_summaries or [])
        _sums = [s.model_dump() for s in _latest]
        # Indices this run INHERITED rather than executed.  Their
        # summaries are absent whenever the resume point sits inside a
        # Call: launch-time seeding walks only the CALLER's tree, so
        # ``seed_replayed_iterations`` finds no block state to write into
        # and drops the whole prefix, while the artifact copies — which
        # need no state — still land.  Selection below reads summaries,
        # so without this a chain of resumes re-runs banked work whose
        # artifacts it is already holding: measured on run 9099930d as
        # 52 of 60 iterations re-run in order to redo 2.
        _carried = (
            {int(_k) for _k in (run.resume_iteration_artifacts or {})}
            if run.resumed_from_block_id == resume_point else set()
        )
        _idxs = parallel_replay_indices(root, resume_point, _sums, _calls)
        if _idxs is None:
            # Serial loop (or not a loop at all — then the prefix is 0 and
            # this is inert).  Artifacts are read in index ORDER and the
            # prefix truncates at the first one missing from disk: a hole
            # would leave the iteration after it binding an empty
            # ``{{previous}}``, which is the failure mode the retention
            # check in serial_replay_prefix exists to avoid.
            for _i in range(serial_replay_prefix(
                root, resume_point, _sums, _calls, inherited=_carried,
            ) or 0):
                _got = storage.read_iteration_artifact(
                    run_id, resume_point, _i)
                if _got is None:
                    break
                fanout_artifacts[_i] = _got
            if fanout_artifacts:
                # Contiguous from 0 by construction, so the count IS the
                # index the loop restarts at.
                serial_start = len(fanout_artifacts)
        else:
            # A gate-cancelled peer's marker is never banked.  Runs written
            # before the executor persisted "cancelled" recorded such peers
            # as passed, and a resume chain carries their markers forward,
            # so both loops below check the artifact itself.
            for _i in _idxs:
                _got = storage.read_iteration_artifact(
                    run_id, resume_point, _i)
                if _got is not None and not is_cancelled_sibling_artifact(_got):
                    fanout_artifacts[_i] = _got
            # Excluding executed indices is what stops the carried set
            # undoing the resume: an index this attempt actually ran must
            # be judged on that record, not on the one it inherited.
            _executed = {
                _s.index for _s in (_st.iteration_summaries or [])
                if not _s.replayed
            }
            for _i in _carried:
                if _i in fanout_artifacts or _i in _executed:
                    continue
                _got = storage.read_iteration_artifact(
                    run_id, resume_point, _i)
                if _got is not None and not is_cancelled_sibling_artifact(_got):
                    fanout_artifacts[_i] = _got
        # Display record for the replayed set, carried verbatim so a
        # preserved iteration keeps its own status and timings rather than
        # reading as though this attempt produced it.  ``replayed=True`` is
        # what keeps them out of every progress aggregate.
        _recorded = {_s.index for _s in _latest}
        for _s in _latest:
            if _s.index in fanout_artifacts:
                fanout_summaries.append(IterationSummary(
                    index=_s.index, status=_s.status,
                    signature=_s.signature, duration_ms=_s.duration_ms,
                    tokens=_s.tokens, has_artifact=True, replayed=True,
                ))
        for _i in sorted(set(fanout_artifacts) - _recorded):
            # Inherited from an attempt further back: this run holds the
            # artifact but never held a summary for it.  Only passes are
            # ever banked, so a carried artifact is by construction a
            # retained pass.
            fanout_summaries.append(IterationSummary(
                index=_i, status="passed", has_artifact=True, replayed=True,
            ))
        if fanout_artifacts:
            logger.info(
                f"resume-from: banking {len(fanout_artifacts)} passed "
                f"iteration(s) of "
                f"{'serial' if _idxs is None else 'parallel'} loop "
                f"{resume_point}"
                + (f", restarting at {serial_start}" if serial_start else "")
                + f" (run {run_id[:8]})"
            )

    return dict(
        card_id=run.card_id,
        source_conversation_id=run.source_conversation_id,
        parameter_overrides=dict(run.parameter_overrides or {}),
        resume_root=root_block,
        resume_card_version=(run.card_snapshot or {}).get("version"),
        resume_from_block_id=resume_point,
        resume_artifacts=resume_artifacts,
        # Reached THROUGH these Calls rather than replaying them whole.
        resume_call_chain=resume_call_chain(root, _calls, resume_point),
        resume_banked_ids=sorted(banked_ids),
        resume_iteration_artifacts=fanout_artifacts,
        resume_iteration_summaries=fanout_summaries,
        # Mid-loop restart position for a serial loop; None for a parallel
        # fan-out (which resumes by index SET) and for a non-loop target.
        resume_from_iteration=serial_start,
        # Lineage: this attempt continues the source run's chain.
        parent_run_id=run.id,
        root_run_id=run.root_run_id or run.id,
        attempt=(run.attempt or 1) + 1,
        resume_kind=(
            "retry_from" if mode in ("retry", "rerun")
            else "continue_from"
        ),
        # The block the USER pointed at — for a continue this is NOT the
        # resume point (that is its successor), and naming the successor
        # here would make the UI report the wrong stage.
        resumed_from_block_id=user_target,
    )
