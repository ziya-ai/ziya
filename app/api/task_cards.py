"""
Task card API endpoints.

CRUD endpoints plus a launch endpoint.  Launch creates a TaskRun,
schedules execution in a background task, and returns immediately
with the run_id.  Clients poll GET /task-runs/{run_id} for status.

Handlers that await nothing are plain ``def`` (Starlette worker pool), as in
app/api/chats.py: they read and decrypt card files and open approval
records, and as zero-await ``async def`` that ran on the event loop.  The
stall watchdog caught the loop in ``get_signature_summary`` (2026-10-09),
which the header re-polls on every window focus.  Only ``launch_task_card``
awaits.  tests/test_task_cards_api_not_event_loop_blocking.py enforces this.
"""

import asyncio
import os
from fastapi import APIRouter, Body, HTTPException, Query
from fastapi.responses import JSONResponse
from pydantic import BaseModel
from typing import Any, List, Optional

from ..models.task_card import (
    # ``Artifact`` is needed to coerce mid-loop resume iteration records,
    # which arrive as plain dicts when read back off disk.
    Artifact, Block, TaskCard, TaskCardCreate, TaskCardUpdate, TaskCardRun,
)
from ..models.task_run import TaskRun, TaskRunCreate, TaskRunBlockState
from ..storage.projects import ProjectStorage
from ..storage.task_cards import TaskCardStorage, build_export
from ..storage.task_runs import TaskRunStorage
# Imported at module level so tests can patch ``app.api.task_cards.execute_block``.
from ..agents.block_executor import execute_block
from ..utils.paths import get_ziya_home, get_project_dir
from ..utils.logging_utils import logger

router = APIRouter(
    prefix="/api/v1/projects/{project_id}/task-cards",
    tags=["task-cards"],
)


def _get_storage(project_id: str) -> TaskCardStorage:
    ziya_home = get_ziya_home()
    project_storage = ProjectStorage(ziya_home)
    project = project_storage.get(project_id)
    if not project:
        raise HTTPException(status_code=404, detail="Project not found")
    return TaskCardStorage(get_project_dir(project_id))


@router.get("", response_model=List[TaskCard])
def list_task_cards(
    project_id: str,
    templates_only: bool = Query(False),
    include_drafts: bool = Query(False),
):
    """List task cards in a project, optionally templates only.

    Drafts are excluded by default — see TaskCardStorage.list.  Signing a
    draft goes through the by-id scope-status endpoint unchanged.
    """
    return _get_storage(project_id).list(
        templates_only=templates_only, include_drafts=include_drafts)


@router.get("/lessons-summary")
def get_lessons_summary(project_id: str):
    """Per-card self-improvement aggregates for the whole deck in one
    request: {card_id: {count, edits_applied, last_ts}}.

    Drives the deck list's 🌱 badge without an N-request burst (the
    same shape the deck already uses for run status).  One ledger
    read regardless of card count.

    MUST be declared before ``get_task_card`` below: FastAPI matches
    routes in declaration order, so with ``/{card_id}`` first this
    literal path would be captured as a card id and 404.  The test
    ``test_summary_route_not_shadowed_by_card_id`` exists to fail if
    this route is ever moved below it.
    """
    # Validates the project exists (404 otherwise) — same gate every
    # other endpoint gets via _get_storage.
    _get_storage(project_id)
    from ..utils.self_improve import LessonLedger
    return {
        "cards": LessonLedger(get_project_dir(project_id)).summary_by_card(),
    }


@router.get("/signature-summary")
def get_signature_summary(project_id: str):
    """Deck-wide list of cards whose privilege escalation is not signed.

    Drives the header-level Task Cards button outline and its tooltip.
    The deck list gets the same answer by calling ``/{card_id}/scope-status``
    once per card, but that endpoint has side effects (it rewrites the
    signer staging file and the approval-TTL breadcrumb) and this indicator
    re-polls on every window focus, so it must be read-only and one request
    regardless of card count.

    MUST be declared before ``get_task_card`` below: FastAPI matches routes
    in declaration order, so with ``/{card_id}`` first this literal path
    would be captured as a card id and 404.
    """
    storage = _get_storage(project_id)
    project = ProjectStorage(get_ziya_home()).get(project_id)
    deck_scope = getattr(project.settings, "taskScope", None) if project else None
    cards = []
    for card in storage.list():
        try:
            rows, _staged = _escalation_rows(
                card, deck_scope, project_id=project_id, card_id=card.id,
                check_approvals=True,
            )
        except Exception as e:  # noqa: BLE001 — one bad card must not blank the indicator
            logger.warning(f"signature-summary skipped card {card.id}: {e}")
            continue
        unsigned = sum(1 for r in rows if r["needsSignature"])
        if unsigned:
            cards.append({
                "id": card.id,
                "name": card.name,
                "unsignedBlocks": unsigned,
            })
    return {"cardsNeedingSignature": cards, "count": len(cards)}


def _export_filename(stem: str) -> str:
    """A download name safe for a Content-Disposition header: one token."""
    import re
    safe = re.sub(r"[^A-Za-z0-9_-]+", "-", stem).strip("-")
    return f"{safe or 'task-cards'}.ziya-task-cards.json"


def _portable_root(project_id: str) -> Optional[str]:
    """The project directory schemas are read from / restored into.  Same
    resolution the launch path uses: request header, else the recorded
    project path when it exists, else None (hints degrade, nothing fails)."""
    from ..context import get_project_root_or_none
    from ..utils.launch_root import resolve_launch_root
    return resolve_launch_root(project_id, get_project_root_or_none())


@router.get("/export")
def export_task_cards(
    project_id: str,
    ids: Optional[str] = Query(
        None, description="Comma-separated card ids; omit for the whole deck"),
):
    """The portable export of the deck, or of the listed cards.

    Drafts are excluded from a whole-deck export — they are
    conversation-only by definition — but an explicitly listed draft id
    IS exported, since the caller named it.

    MUST be declared before ``get_task_card`` below (declaration-order
    routing, same as the two summary routes above).
    """
    storage = _get_storage(project_id)
    if ids:
        wanted = [i.strip() for i in ids.split(",") if i.strip()]
        cards = []
        for cid in wanted:
            card = storage.get(cid)
            if not card:
                raise HTTPException(status_code=404,
                                    detail=f"Task card not found: {cid}")
            cards.append(card)
        stem = cards[0].name if len(cards) == 1 else "task-cards"
    else:
        cards = storage.list()
        stem = "task-cards"
    return JSONResponse(
        content=build_export(cards, _portable_root(project_id)),
        headers={"Content-Disposition":
                 f'attachment; filename="{_export_filename(stem)}"'},
    )


def _unwrap_import_body(payload: Any):
    """``POST /import`` takes either the portable payload itself or
    ``{"payload": <portable>, "cwd_map": {src: dst}}``.  The wrapper is
    unambiguous: an envelope has ``cards``, a bare card has ``root``."""
    if (isinstance(payload, dict) and "payload" in payload
            and "cards" not in payload and "root" not in payload):
        cwd_map = payload.get("cwd_map") or {}
        if not isinstance(cwd_map, dict) or any(
                not isinstance(k, str) or not (v is None or isinstance(v, str))
                for k, v in cwd_map.items()):
            raise HTTPException(
                status_code=400,
                detail="cwd_map must map source path strings to target path "
                       "strings (or null to clear)")
        return payload["payload"], cwd_map
    return payload, {}


@router.post("/import/inspect")
def inspect_task_card_import(project_id: str, payload: Any = Body(...)):
    """What an import would need from this machine, before writing anything.

    Returns ``{"cwds": [...], "count": n}``: the distinct absolute
    ``scope.cwd`` paths in the payload (paths from the exporting machine,
    which the executor would confine to this project's root — see
    ``portable_cwds``) and the number of cards.  The import UI shows each
    path with a directory picker and sends the chosen mapping back as
    ``cwd_map`` on ``/import``.  Nothing is created or validated here; a
    payload that is not a card export is a 400, the same as ``/import``.
    """
    from ..storage.task_cards import portable_cards_from_payload, portable_cwds
    payload, _ = _unwrap_import_body(payload)
    try:
        cards = portable_cards_from_payload(payload)
        cwds = portable_cwds(payload)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    return {
        "cwds": cwds,
        "count": len(cards),
        "project_root": _portable_root(project_id),
    }


@router.post("/import", status_code=201)
def import_task_cards(project_id: str, payload: Any = Body(...)):
    """Create cards from a portable export (or a bare card / list).

    Nothing is written unless every entry validates (400 otherwise).
    Returns ``{"cards": [...], "warnings": [...]}``; see
    ``TaskCardStorage.import_cards`` for what warns.  Imported cards
    carry NO signed approvals — their block ids are new — so an
    escalating card shows as unsigned in the deck until signed here.

    Each created card is also run through the launch preflight against
    THIS host (tools, skills, MCP servers named in ``requires`` and every
    scope), and anything missing is appended to ``warnings``.  The export
    side fills ``requires`` from the tree when the author wrote none, so
    this is where "this card wants a Jira server you do not have" is said
    — at import, not an hour into a run.

    The body may be wrapped as ``{"payload": ..., "cwd_map": {...}}`` to
    rewrite absolute ``scope.cwd`` paths from the exporting machine to
    local directories (``/import/inspect`` lists them).
    """
    payload, cwd_map = _unwrap_import_body(payload)
    project_root = _portable_root(project_id)
    try:
        created, warnings = _get_storage(project_id).import_cards(
            payload, project_root=project_root,
            cwd_map=cwd_map or None)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    for card in created:
        try:
            from ..utils.task_card_preflight import run_preflight
            pre = run_preflight(card, project_id=project_id, project_root=project_root)
            if not pre.ok:
                warnings.extend(f"{card.name!r}: {m}" for m in pre.messages())
        except Exception as e:  # noqa: BLE001 — advisory only
            logger.debug(f"import preflight skipped for {card.id}: {e}")
    return {
        "cards": [c.model_dump() for c in created],
        "warnings": warnings,
        "count": len(created),
    }


@router.get("/{card_id}", response_model=TaskCard)
def get_task_card(project_id: str, card_id: str):
    card = _get_storage(project_id).get(card_id)
    if not card:
        raise HTTPException(status_code=404, detail="Task card not found")
    return card


@router.get("/{card_id}/export")
def export_task_card(project_id: str, card_id: str):
    """Portable export of one card — same envelope as ``/export``."""
    card = _get_storage(project_id).get(card_id)
    if not card:
        raise HTTPException(status_code=404, detail="Task card not found")
    return JSONResponse(
        content=build_export([card], _portable_root(project_id)),
        headers={"Content-Disposition":
                 f'attachment; filename="{_export_filename(card.name)}"'},
    )


def _walk_blocks(block, ancestors=()):
    """Depth-first walk of a card's block tree (root + nested bodies).

    Yields ``(block, ancestor_scopes)`` where ``ancestor_scopes`` is the
    root→parent tuple of scopes above ``block`` (its own scope is NOT
    included — callers merge it in themselves)."""
    yield block, ancestors
    for child in (getattr(block, "body", None) or []):
        yield from _walk_blocks(child, ancestors + (getattr(block, "scope", None),))


def _denial_reason_message(reason: str) -> str:
    """Human-readable explanation for a scope_approvals denial code.

    Mirrors the reason codes returned by
    ``scope_approvals.is_scope_authorized_with_reason`` — kept here (rather
    than in scope_approvals) since it's presentation, not authorization logic.
    """
    if reason == "no_record":
        return "Not yet signed."
    if reason == "scope_hash_mismatch":
        return "Signed for an earlier version of this scope — re-sign after editing."
    if reason == "signature_invalid":
        return "Signature failed verification — re-sign with the current root key."
    if reason.startswith("unbounded_approval_requires_expiry:"):
        max_s = reason.split(":", 1)[1]
        days = int(max_s) // 86400 if max_s.isdigit() else "?"
        return (f"Signed without an expiry, but policy requires approvals to "
                f"expire within {days} day(s) — re-sign to pick up an expiry.")
    if reason.startswith("approval_lifetime_exceeds_policy:"):
        return "Signed lifetime exceeds the policy's maximum — re-sign with a shorter --ttl-days."
    if reason == "malformed_expiry":
        return "Approval record has an unreadable expiry — re-sign."
    return "Escalation not authorized."


def _escalation_rows(
    card, deck_scope, *, project_id: str = "", card_id: str = "",
    check_approvals: bool = True,
):
    """Per-leaf-task escalation rows for a card — saved OR unsaved.

    Shared by the saved-card status endpoint and the unsaved-proposal
    preview endpoint so both derive escalation through the SAME floor
    subtraction (``scope_canonical.task_escalation_block``).  Deriving it
    client-side instead would either cry wolf on a card writing only
    inside a floor safe-write path like ``.ziya/`` or — the direction
    that actually matters — miss a real grant whose command happens to
    look familiar.

    ``check_approvals=False`` is the proposal case: the spec's blocks
    carry no persisted ids yet, so no approval could exist for them and
    no ``signCommand`` is mintable.  Every escalating row comes back
    ``authorized=False`` / ``needsSignature=True``, and nothing is
    staged for the out-of-process signer.

    Returns ``(rows, staged_scopes)``; ``staged_scopes`` is always empty
    when ``check_approvals`` is False.
    """
    from app.config import scope_canonical as sc
    from app.utils import scope_approvals as sa
    from app.models.task_card import merge_scopes

    rows = []
    staged_scopes = {}  # "project:card:block" -> {name, scope} for the signer
    for position, (block, ancestor_scopes) in enumerate(_walk_blocks(card.root)):
        # Only LEAF task blocks are reportable.  The runtime gate lives in
        # execute_task_block (authorize_scope keyed on block.id), and
        # block_executor calls that for block_type == "task" only — a
        # container's own scope is never hashed under the container's id.
        #
        # Reporting a container therefore emitted a signCommand for an id
        # nothing ever checks: signing it wrote a record the gate never
        # reads, so the operator saw "✓ Signed" and the card still ran at
        # the floor.  Worse, because an ancestor's scope is merged into
        # each descendant's effective scope, the container and its leaf
        # produce the SAME hash — so the editor showed one escalation
        # twice, and only one of the two sign commands had any effect.
        #
        # Containers still contribute their privileges: they arrive here
        # via ``ancestor_scopes`` in the merge below, which is what makes
        # the leaf's hash cover them.  Skipping the container drops the
        # duplicate row, not the grant.
        if getattr(block, "block_type", None) != "task":
            continue
        own_scope = getattr(block, "scope", None)
        scope = merge_scopes(deck_scope, card.scope, *ancestor_scopes, own_scope)
        escalation = sc.task_escalation_block(scope)
        if not escalation:
            continue  # no privilege-bearing escalation -> nothing to approve
        # An unsaved spec's blocks have id "" (ids are assigned by
        # TaskCardStorage.create), and several of them would collide on
        # that empty string as a display key.  Fall back to a positional
        # key, which keeps the rows distinct without implying a
        # persisted identity the caller could sign against.
        block_id = getattr(block, "id", "") or ""
        row_key = block_id or f"#{position}"
        authorized = False
        denial_reason = None
        if check_approvals:
            try:
                # Read-only "is it signed yet?" query, re-polled on every
                # window focus; the runtime gate logs real denials.
                authorized, denial_reason = sa.is_scope_authorized_with_reason(
                    block_id, scope, log=False)
            except Exception as e:  # noqa: BLE001 — must never 500 the editor
                logger.warning(f"scope-status check failed for {block_id}: {e}")
                authorized = False
                denial_reason = "check_failed"
        sign_command = ""
        if check_approvals and not authorized:
            sign_command = sc.approve_command(
                "--task", card_id, "--block", block_id, "--project", project_id)
            # Stage the DECRYPTED scope so the out-of-process signer (which
            # runs under sudo with no plugin system / KEK and therefore
            # cannot decrypt the card itself) can recompute the identical
            # scope hash.  Stage the full scope shape (shell_commands +
            # paths) that task_escalation_block reads, NOT the reduced
            # escalation block, so the signer's hash matches what the
            # runtime gate re-derives.  This cannot widen authority: the
            # gate independently re-hashes the real card, so a stale
            # staging just fails the match and clamps to floor.
            staged_scopes[f"{project_id}:{card_id}:{block_id}"] = {
                "name": getattr(block, "name", "") or "",
                "scope": {
                    "shell_commands": list(getattr(scope, "shell_commands", []) or []),
                    "paths": [
                        {"path": getattr(e, "path", None),
                         "write": bool(getattr(e, "write", False))}
                        for e in (getattr(scope, "paths", []) or [])
                    ],
                },
            }
        rows.append({
            "blockId": row_key,
            "name": getattr(block, "name", "") or "",
            "hasEscalation": True,
            "authorized": bool(authorized),
            # True whenever this block's escalation is not currently
            # active.  The single field every UI surface reads to decide
            # whether to say "needs signing" — so the proposal block, the
            # live preview and the deck badge cannot drift apart.
            "needsSignature": not authorized,
            "escalation": {k: list(v) for k, v in escalation.items()},
            "signCommand": sign_command,
            "denialReason": denial_reason,
            "denialMessage": (_denial_reason_message(denial_reason)
                              if denial_reason else None),
        })
    return rows, staged_scopes


@router.get("/{card_id}/scope-status")
def get_card_scope_status(project_id: str, card_id: str):
    """Per-block escalation-approval status for a card (ASR F-001).

    For every LEAF TASK block whose EFFECTIVE scope (deck-level project
    scope + the card's own scope + every ancestor block's scope + its
    own, merged additively — see app.models.task_card.merge_scopes)
    grants a privilege escalation (shell_commands or writable paths),
    report whether a signed approval record matches the CURRENT
    effective-scope hash. Drives the "needs approval" banner in
    TaskCardEditor.

    Container blocks are not reported: only leaf tasks are gated at
    runtime (see the walk below). Their scopes still count, arriving via
    each descendant's ancestor chain.
    Blocks with no escalation (or restriction-only scopes) are omitted — they
    run at the floor and need no approval. The signCommand is the exact
    ``ziya-approve`` invocation that mints the missing record.
    """
    from app.utils import scope_approvals as sa

    # Refresh the approval-TTL breadcrumb the out-of-process signer reads to
    # auto-stamp a policy-compliant expires_at. It is otherwise written only
    # once at server startup (main.py), which is racy and permanent: if the
    # policy bound was unresolved at that moment, the build predates that
    # writer, or the policy was tightened after startup, the file is missing
    # or stale and the signer mints an UNBOUNDED approval that the fail-closed
    # TTL gate then rejects ("Signed without an expiry" — re-sign loop that
    # never converges). This endpoint runs immediately before the operator
    # copies signCommand and signs, has the live in-process policy, and
    # already writes under get_ziya_home(), so it is the natural refresh
    # point. Best-effort: never fail the editor's status check over UX state.
    try:
        sa.write_approval_policy_breadcrumb()
    except Exception as e:  # noqa: BLE001
        logger.warning(f"Could not refresh approval-TTL breadcrumb: {e}")

    card = _get_storage(project_id).get(card_id)
    if not card:
        raise HTTPException(status_code=404, detail="Task card not found")

    project = ProjectStorage(get_ziya_home()).get(project_id)
    deck_scope = getattr(project.settings, "taskScope", None) if project else None

    blocks, staged_scopes = _escalation_rows(
        card, deck_scope, project_id=project_id, card_id=card_id,
        check_approvals=True,
    )

    # Merge-write the staging file: replace this card's entries (drop stale ones
    # for blocks now approved/changed), preserve other cards' staged scopes.
    try:
        import json as _json
        staging_path = get_ziya_home() / "pending_task_approvals.json"
        try:
            existing = _json.loads(staging_path.read_text())
            if not isinstance(existing, dict):
                existing = {}
        except (OSError, ValueError):
            existing = {}
        prefix = f"{project_id}:{card_id}:"
        existing = {k: v for k, v in existing.items() if not k.startswith(prefix)}
        existing.update(staged_scopes)
        staging_path.parent.mkdir(parents=True, exist_ok=True)
        staging_path.write_text(_json.dumps(existing, indent=2))
    except Exception as e:  # noqa: BLE001 — staging is best-effort; never 500 the editor
        logger.warning(f"Could not stage task scopes for signing: {e}")

    # One invocation that signs every unapproved block in this card. Offered
    # only when it actually saves work (>1 unsigned block): a card with three
    # escalating blocks otherwise makes the UI present three near-identical
    # sudo lines, which is the wall of text users skip rather than read.
    # Minted here rather than assembled in the frontend so the CLI's flag
    # vocabulary lives in one place — a client-built string rots silently.
    _unsigned = [b for b in blocks if not b["authorized"]]
    from app.config.scope_canonical import approve_command
    sign_all_command = (
        approve_command("--task", card_id, "--project", project_id, "--all")
        if len(_unsigned) > 1 else ""
    )

    return {
        "cardId": card_id,
        "preview": False,
        "anyUnapproved": any(not b["authorized"] for b in blocks),
        "anyNeedsSignature": any(b["needsSignature"] for b in blocks),
        "signAllCommand": sign_all_command,
        "blocks": blocks,
    }


@router.post("/scope-preview")
def preview_card_scope(project_id: str, body: TaskCardCreate):
    """Escalation preview for an UNSAVED card spec.

    Exists because the by-id status endpoint cannot answer for a spec
    that was never persisted.  The AI-authored proposal block and its
    preview modal used a synthetic ``'draft'`` id, so they requested
    ``/task-cards/draft/scope-status``, took the 404, and silently
    rendered no warning — making the one moment the user decides whether
    to run a model-authored card the one moment its privilege escalation
    was invisible.

    Reports the same rows as ``scope-status`` but with
    ``authorized=False`` / ``needsSignature=True`` throughout: the spec's
    blocks have no persisted ids, so no approval could exist for them and
    no ``signCommand`` is mintable until the card is saved.  Read-only —
    persists nothing and stages nothing for the signer, so previewing a
    proposal the user never accepts leaves no trace.
    """
    project = ProjectStorage(get_ziya_home()).get(project_id)
    if not project:
        raise HTTPException(status_code=404, detail="Project not found")
    deck_scope = getattr(project.settings, "taskScope", None)

    # The deck scope is included for the same reason the saved path
    # includes it: it is a real layer of the effective scope, so omitting
    # it here would under-report escalation that the run will actually
    # request.  A TaskCardCreate exposes ``root`` and ``scope`` exactly as
    # a TaskCard does, so the walk needs no adapter.
    blocks, _staged = _escalation_rows(body, deck_scope, check_approvals=False)
    return {
        "cardId": "",
        "preview": True,
        "anyUnapproved": any(not b["authorized"] for b in blocks),
        "anyNeedsSignature": any(b["needsSignature"] for b in blocks),
        # No persisted block ids exist, so no approval is mintable — same
        # reason each row's signCommand is "".
        "signAllCommand": "",
        "blocks": blocks,
    }


@router.post("", response_model=TaskCard, status_code=201)
def create_task_card(project_id: str, body: TaskCardCreate):
    return _get_storage(project_id).create(body)


@router.put("/{card_id}", response_model=TaskCard)
def update_task_card(project_id: str, card_id: str, body: TaskCardUpdate):
    card = _get_storage(project_id).update(card_id, body)
    if not card:
        raise HTTPException(status_code=404, detail="Task card not found")
    return card


@router.delete("/{card_id}", status_code=204)
def delete_task_card(project_id: str, card_id: str):
    if not _get_storage(project_id).delete(card_id):
        raise HTTPException(status_code=404, detail="Task card not found")


@router.post("/{card_id}/duplicate", response_model=TaskCard, status_code=201)
def duplicate_task_card(
    project_id: str, card_id: str,
    as_template: bool = Query(False),
):
    card = _get_storage(project_id).duplicate(card_id, as_template=as_template)
    if not card:
        raise HTTPException(status_code=404, detail="Task card not found")
    return card


@router.get("/{card_id}/lessons")
def get_card_lessons(
    project_id: str, card_id: str,
    limit: int = Query(200, ge=1, le=2000),
):
    """The card's self-improvement history: every judge verdict and
    every applied text revision, newest first.

    Read from the project's lesson ledger (app.utils.self_improve.
    LessonLedger) — the durable record; ``improve_revision`` WS events
    are transient and expire with the relay's replay buffer.  The card
    must exist (404 otherwise) so a deleted card's residual ledger
    entries don't render as a ghost history.
    """
    if not _get_storage(project_id).get(card_id):
        raise HTTPException(status_code=404, detail="Task card not found")
    from ..utils.self_improve import (
        JUDGE_ERROR_VERDICT, LessonLedger, stop_streaks,
    )
    records = LessonLedger(get_project_dir(project_id)).for_card(
        card_id, limit=limit)
    return {
        "card_id": card_id,
        "count": len(records),
        "edits_applied": sum(1 for r in records if r.get("applied")),
        "judge_errors": sum(
            1 for r in records if r.get("verdict") == JUDGE_ERROR_VERDICT),
        # Per-block trailing runs of consecutive stops — an overlay the
        # panel folds onto the rows; the rows themselves are all kept.
        "stop_streaks": stop_streaks(records),
        # Newest first for display; the ledger stores oldest-first.
        "lessons": list(reversed(records)),
    }


class LessonRevertRequest(BaseModel):
    """Identifies the applied revision to revert by content hash.

    ``patch_hash`` (not a ledger index) because the ledger is capped
    and oldest-dropped — an index is not stable across appends, and a
    hash also cannot revert a DIFFERENT record than the one the user
    was shown.  ``block_id`` disambiguates the same text applied at
    two blocks.
    """
    patch_hash: str
    block_id: str


@router.post("/{card_id}/lessons/revert")
def revert_card_lesson(
    project_id: str, card_id: str, body: LessonRevertRequest,
):
    """Write an applied revision's pre-image back onto the live card.

    The pre-image is a text patch like any other, so it flows through
    the same guarded path the improvement itself used
    (persist_patch_to_card): field whitelist, existing-id keying,
    structure fingerprint.  Privilege and signed approvals are
    untouched by construction.
    """
    if not _get_storage(project_id).get(card_id):
        raise HTTPException(status_code=404, detail="Task card not found")
    from ..utils.self_improve import LessonLedger, revert_lesson_patch
    records = LessonLedger(get_project_dir(project_id)).for_card(
        card_id, limit=2000)
    # Newest matching record wins — the same patch_hash can only recur
    # across blocks (the oscillation guard blocks a same-block repeat).
    match = next(
        (r for r in reversed(records)
         if r.get("patch_hash") == body.patch_hash
         and r.get("block_id") == body.block_id and r.get("applied")),
        None,
    )
    if not match:
        raise HTTPException(
            status_code=404, detail="No applied revision with that hash")
    if not match.get("pre_image"):
        raise HTTPException(
            status_code=409, detail=(
                "Revision predates pre-image capture and cannot be "
                "auto-reverted; edit the card text directly."))
    reverted = revert_lesson_patch(project_id, card_id, match)
    return {"success": reverted, "card_id": card_id,
            "block_id": body.block_id}


def _seed_block_states(run_storage: TaskRunStorage, run_id: str, block: Block) -> None:
    """Pre-populate TaskRun.block_states so append_iteration_summary
    has a place to write.  Walks the tree depth-first."""
    if block.id:
        run_storage.set_block_state(run_id, TaskRunBlockState(
            block_id=block.id, block_type=block.block_type, status="queued",
        ))
    for child in block.body or []:
        _seed_block_states(run_storage, run_id, child)

async def _launch_run_for_card(
    project_id: str,
    card_id: str,
    source_conversation_id=None,
    parameter_overrides=None,
    resume_root: Block = None,
    resume_from_block_id: str = None,
    resume_artifacts: dict = None,
    parent_run_id: str = None,
    root_run_id: str = None,
    attempt: int = 1,
    resume_kind: str = None,
    resumed_from_block_id: str = None,
    resume_from_iteration: int = None,
    resume_iteration_artifacts: dict = None,
    resume_iteration_summaries: list = None,
    resume_call_chain: list = None,
    resume_banked_ids: list = None,
    resume_card_version: int = None,
    launch_context: str = "interactive",
    scope_stack: list = None,
) -> TaskRun:
    """Shared helper: validates the card, creates a TaskRun, seeds
    block_states, and schedules the background executor task.
    Returns the run immediately.

    Used by the plain /launch endpoint and by the binding-creation
    endpoint, which needs the run_id before recording the binding.

    Resume mode (the three ``resume_*`` args, set together by the
    resume-from-block endpoint) creates a NEW run rather than reviving
    the old one, keeping the source run as an immutable record.  It
    differs from a normal launch in three ways:

    * ``resume_root`` is the source run's ``card_snapshot`` tree, not
      the live card — the snapshot carries the same block ids the source
      run's ``block_states`` are keyed by, and it is immune to card
      edits made since that run.
    * ``resume_artifacts`` maps block id → the source run's recorded
      Artifact.  Blocks ahead of the target replay these instead of
      executing, so the resumed blocks still see prior deck state via
      {{sibling("id")}} / {{previous_sibling}}.
    * ``resume_from_block_id`` is where real execution begins; see the
      gate in block_executor.execute_block.

    The five lineage args are recorded on the run so the GUI can state
    the relationship between attempts rather than showing an unexplained
    second tile.  ``resumed_from_block_id`` is the block the USER
    pointed at, which for a continue is deliberately NOT
    ``resume_from_block_id`` (that is its successor) — see
    app.utils.resume_targets.
    """
    storage = _get_storage(project_id)
    card = storage.get(card_id)
    if not card:
        raise HTTPException(status_code=404, detail="Task card not found")

    # The tree this run actually executes.  Resume uses the source
    # run's snapshot so block ids line up with the artifacts being
    # replayed; a normal launch uses the live card.
    root_block = resume_root if resume_root is not None else card.root

    # ── Structural validation ───────────────────────────────────
    # Block sets extra="allow" and declares no validators, so an
    # authoring defect is accepted silently and surfaces only when the
    # executor reaches the block.  For a long fan-out that is hours in;
    # for an orchestrator whose Call blocks ARE the deck, a typo in the
    # last target costs every earlier phase before it is discovered.
    #
    # Errors block the launch, warnings do not — refusing to run on a
    # warning would be a behaviour change rather than a safety net.
    #
    # Deliberately raises rather than minting a held run: this executes
    # synchronously in the request (unlike the credentials preflight
    # below, which runs inside the background coroutine where no HTTP
    # response is left to fail), so a 422 reaches the caller directly.
    # A run record would also be actively wrong — record_run() bumps
    # run_count, so a launch that never executed would corrupt the
    # deck's "never run" vs "has history" distinction, and a held run
    # advertises resume affordances for progress that does not exist.
    # The refusal is persisted to its own append-only log instead.
    #
    # Resume paths are validated too: they execute a snapshot tree, and
    # a snapshot of a broken card is still broken.
    _skip_validation = os.environ.get(
        "ZIYA_SKIP_CARD_VALIDATION", "",
    ).strip().lower() in ("1", "true", "yes")
    if not _skip_validation:
        try:
            from ..context import get_project_root_or_none as _get_root
            from ..utils.task_card_validation import validate_card_tree
            _vres = validate_card_tree(
                root_block, project_id=project_id, project_root=_get_root(),
            )
        except Exception as e:  # noqa: BLE001
            # A validator fault must never be the reason a launch fails.
            logger.warning(f"📋 TASK_LAUNCH: validation skipped: {e}")
            _vres = None
        if _vres is not None:
            for _w in _vres.warnings:
                logger.info(f"📋 TASK_LAUNCH: warning [{_w.path}]: {_w.message}")
            if not _vres.ok:
                logger.warning(
                    f"📋 TASK_LAUNCH: refused - {len(_vres.errors)} "
                    f"structural error(s) in card {card_id[:8]}"
                )
                # Record the refusal.  These are the only trace of the
                # defect class that never becomes a run, so they are the
                # one class nobody pays for and therefore nobody
                # remembers.  Best-effort by construction: the sink must
                # not turn an actionable 422 into a 500.
                try:
                    from ..storage.task_card_refusals import (
                        RefusalLog, build_refusal_record,
                    )
                    RefusalLog(get_project_dir(project_id)).record(
                        build_refusal_record(
                            card_id=card_id,
                            card_name=card.name or "",
                            result=_vres,
                            is_resume=resume_root is not None,
                            project_id=project_id,
                        )
                    )
                except Exception as e:  # noqa: BLE001
                    logger.debug(f"📋 TASK_LAUNCH: refusal not logged: {e}")
                raise HTTPException(
                    status_code=422,
                    detail={
                        "message": (
                            "Task card has structural errors and was not "
                            "launched."
                        ),
                        "errors": [
                            {"message": f.message, "block_id": f.block_id,
                             "path": f.path}
                            for f in _vres.errors
                        ],
                        "warnings": [
                            {"message": f.message, "block_id": f.block_id,
                             "path": f.path}
                            for f in _vres.warnings
                        ],
                    },
                )

    # Environment preflight: skills, tools and MCP servers the card names
    # (requires block + every scope).  Missing items are logged and, for a
    # card with ``requires.strict``, refuse the launch with 412 so a batch
    # caller sees the cause instead of a confident, wrong run.  Mirrors
    # ``cli_card_runner.run_card`` / ``ziya task --strict``.
    try:
        from ..context import get_project_root_or_none as _get_root2
        from ..utils import task_card_preflight as _preflight
        # Off the event loop: the skill check builds a SkillStorage, which
        # scans every skill root and tokenizes every SKILL.md body.
        _pre = await asyncio.to_thread(
            _preflight.run_preflight, card,
            project_id=project_id, project_root=_get_root2(),
        )
    except Exception as e:  # noqa: BLE001 — a preflight fault must never block a launch
        logger.warning(f"📋 TASK_LAUNCH: preflight skipped: {e}")
        _pre = None
    if _pre is not None and not _pre.ok:
        for _m in _pre.messages():
            logger.warning(f"📋 TASK_LAUNCH: requirement missing: {_m}")
        if _pre.refuse:
            raise HTTPException(
                status_code=412,
                detail={
                    "message": "Task card requires skills, tools or MCP servers that "
                               "are not available; not launched (requires.strict).",
                    "missing": _pre.messages(),
                },
            )

    # Deck-level (project-wide) permissions baseline — the outermost
    # scope layer, merged additively with the card's own scope and
    # every ancestor block's scope (see app.models.task_card.merge_scopes
    # and app.agents.block_executor.ExecutionContext.effective_scope).
    project = ProjectStorage(get_ziya_home()).get(project_id)
    deck_scope = getattr(project.settings, "taskScope", None) if project else None

    run_storage = TaskRunStorage(get_project_dir(project_id))
    run = run_storage.create(TaskRunCreate(
        card_id=card_id,
        source_conversation_id=source_conversation_id,
        # A user action (the /launch and binding endpoints, resume-from-
        # block, /goal resume) has a live HITL channel: "interactive".  The
        # scheduler resuming a fire held part-way passes "headless", as its
        # fires are (app/agents/task_scheduler._resume_part_way).
        launch_context=launch_context,
        # Recorded on the run alongside card_snapshot so the run is
        # reproducible from its own record.  ExecutionContext.overrides
        # (seeded below) is in-memory only and outranks State blocks, so
        # a resume that could not read these back would silently fall
        # back to the card's authored baselines.
        parameter_overrides=dict(parameter_overrides or {}),
        parent_run_id=parent_run_id,
        root_run_id=root_run_id,
        attempt=attempt,
        resume_kind=resume_kind,
        resumed_from_block_id=resumed_from_block_id,
        # Mid-loop resume position, recorded on the run so the attempt is
        # reproducible from its own record and the UI can say which
        # iteration was resumed rather than only which block.
        resume_from_iteration=resume_from_iteration,
        resume_iteration_artifacts={
            int(k): v for k, v in (resume_iteration_artifacts or {}).items()
        },
    ))
    storage.record_run(card_id)
    _seed_block_states(run_storage, run.id, root_block)

    # Mid-loop resume: install the replayed prefix as this run's own
    # record.  Must come AFTER _seed_block_states (which replaces the
    # whole state object, wiping iteration_summaries) and BEFORE the
    # executor coroutine is scheduled below (both write the full run
    # file, so an interleaving would lose records).
    #
    # Without this the resumed run recorded only the iterations it
    # executed, so a resume at 3 of 5 rendered a two-dot strip counting
    # from 1 — indistinguishable from a fresh two-iteration run, and
    # reading as though the three banked iterations had been thrown away.
    # They had not; nothing said so.
    #
    # Also fires for a PARALLEL fan-out resume, which banks an index SET
    # rather than a prefix and therefore leaves ``resume_from_iteration``
    # unset — gating on that alone dropped the display record for exactly
    # the shape where the most work is preserved, so a 19-of-20 resume
    # rendered a one-dot strip.
    if resumed_from_block_id and (
        resume_from_iteration or resume_iteration_artifacts
    ):
        try:
            from ..models.task_run import IterationSummary
            prefix = [
                IterationSummary(**s) if isinstance(s, dict) else s
                for s in (resume_iteration_summaries or [])
            ]
            run_storage.seed_replayed_iterations(
                run.id, resumed_from_block_id, prefix,
                # A resume point inside a called card has no seeded state
                # yet: _seed_block_states above walks only ``root_block``,
                # and a Call names its callee rather than inlining it.
                # Safe specifically here — the resume endpoint located this
                # id in the card snapshot or a call snapshot before banking
                # a single artifact against it, so it is a block this run
                # will genuinely execute, not a stale or misspelled id.
                block_type="repeat",
                create_if_missing=True,
            )
            # Copy the carried artifacts into THIS run's iteration files.
            # The dot strip's open action fetches
            # /task-runs/{this_run}/iterations/{block}/{index}, so without
            # the copy every replayed dot is a visible circle that 404s on
            # click — worse than an absent dot, since it looks openable.
            # Also makes the run self-contained: the source may be deleted
            # while this one is still going.
            for idx, val in (resume_iteration_artifacts or {}).items():
                if val is None:
                    continue
                art = val if isinstance(val, Artifact) else Artifact(**val)
                run_storage.write_iteration_artifact(
                    run.id, resumed_from_block_id, int(idx), art,
                )
        except Exception as e:
            # Non-fatal: the prefix is a display and audit convenience.
            # Failing the launch over it would trade a cosmetic gap for
            # the lost work the whole resume path exists to recover.
            logger.warning(
                f"📋 TASK_LAUNCH: replayed-prefix seeding failed: {e}"
            )

    # Snapshot the card definition at launch so later edits to the card
    # cannot retroactively rewrite what this run is displayed to have
    # executed.  Uses the same block ids the run's block_states
    # reference, keeping the run map consistent after edits too.
    try:
        run_storage.set_card_snapshot(run.id, {
            "name": card.name,
            "description": card.description,
            # For a RESUME, ``root_block`` is the source run's snapshot
            # tree, so the honest version is the source's — carried in via
            # ``resume_card_version`` — not the live card's, which may have
            # moved on since.  A fresh launch executes the live card, so
            # ``card.version`` is exact.  ``None`` only when a pre-
            # versioning source run is resumed: that tree's version is
            # genuinely unrecorded, and inventing one would misattribute.
            "version": (
                resume_card_version if resume_root is not None
                else getattr(card, "version", 1)
            ),
            # ``root_block``, not ``card.root``: a resumed run must
            # snapshot the tree it actually executes (the source run's
            # snapshot), or its own block_states would be keyed by ids
            # from a tree its snapshot does not describe — and a later
            # resume-of-a-resume would read a mismatched tree.
            "root": root_block.model_dump(),
        })
    except Exception as e:
        logger.warning(f"📋 TASK_LAUNCH: card_snapshot capture failed: {e}")

    from ..context import get_project_root_or_none
    from ..utils.launch_root import resolve_launch_root
    # Falls back to the project's own directory when the launching request
    # carried no X-Project-Root (scripts, curl, model tool calls); without
    # it the run worked in the server process's cwd (run ecf5fa24).
    project_root = resolve_launch_root(project_id, get_project_root_or_none())

    # Capture an audit-trail snapshot of effective permissions before
    # the run starts.  Done once at launch so later edits to the card
    # don't rewrite history; this is what lets us reconstruct *what
    # the agent was actually allowed to do* after the fact.
    try:
        from ..models.task_card import merge_scopes
        from ..utils.permissions_snapshot import build_permissions_snapshot
        snapshot = build_permissions_snapshot(
            root_block=root_block, project_root=project_root,
            deck_scope=deck_scope,
            # A scheduler resume's schedule-block scope is an ancestor
            # layer at run time (scope_stack below), as in _fire_one.
            card_scope=(merge_scopes(card.scope, *scope_stack) if scope_stack
                        else card.scope),
        )
        run_storage.set_permissions_snapshot(run.id, snapshot)
    except Exception as e:
        # Non-fatal — missing audit trail shouldn't block task execution.
        logger.warning(f"📋 TASK_LAUNCH: permissions_snapshot capture failed: {e}")

    # Hand the run to the shared driver (app/agents/run_driver.py): the
    # same coroutine the scheduler uses, so an interactive run and a
    # scheduled fire record outcomes, hold on infrastructure faults, take
    # the executor lock and clean up jobs identically.  start_run keeps
    # the task handle in live_runs — the only in-process lever that can
    # interrupt a run stuck inside a block.  ``_execute`` defers the lookup
    # of ``execute_block`` to call time so a test that patches this
    # module's name is honoured.
    from ..agents.run_driver import RunLaunch, start_run

    async def _execute(block, ctx):
        return await execute_block(block, ctx)

    start_run(RunLaunch(
        run_id=run.id, root=root_block, project_id=project_id,
        project_root=project_root, card=card, run_storage=run_storage,
        deck_scope=deck_scope,
        project_path=getattr(project, "path", None) or project_root,
        overrides=dict(parameter_overrides or {}),
        context_kwargs=dict(
            root_card_label=(card.name or card.id),
            resume_from_block_id=resume_from_block_id,
            resume_skipping=bool(resume_from_block_id),
            resume_artifacts=dict(resume_artifacts or {}),
            resume_from_iteration=resume_from_iteration,
            resume_iteration_artifacts={
                int(k): (v if isinstance(v, Artifact) else Artifact(**v))
                for k, v in (resume_iteration_artifacts or {}).items()
                if v is not None
            },
            resume_call_chain=list(resume_call_chain or []),
            resume_banked_ids=set(resume_banked_ids or []),
            # The schedule block is not in the tree a scheduled run executes
            # (task_scheduler._resolve_body_root), so the scheduler seeds its
            # scope onto the stack; a resume of such a run does the same.
            **({"scope_stack": list(scope_stack)} if scope_stack else {}),
        ),
        execute=_execute,
    ))
    logger.info(f"🚀 Task card launched: {card.name} → run {run.id[:8]} (task scheduled)")
    return run


@router.post("/{card_id}/launch")
async def launch_task_card(
    project_id: str, card_id: str, body: TaskCardRun,
) -> TaskRun:
    """Launch a task card — create a TaskRun and start executing in
    the background.  Returns the run immediately; clients poll the
    task-runs endpoints for status and the final artifact.
    """
    return await _launch_run_for_card(
        project_id=project_id, card_id=card_id,
        source_conversation_id=body.source_conversation_id,
        parameter_overrides=body.parameter_overrides,
    )


@router.get("/{card_id}/schedule-state")
def get_schedule_state(project_id: str, card_id: str) -> dict:
    """Return the scheduler's per-card fire-history record.

    Always carries ``registered`` / ``enabled`` (the registration flags the
    schedule status line reads).  No fire-history keys if the card has no
    schedule block, or has one but has never fired yet.  When populated:

        {
          "block_id":      "<schedule block id>",
          "next_fire_at":  <epoch ms or null>,
          "last_fire_at":  <epoch ms or null>,
          "fires_so_far":  <int>,
          "run_ids":       ["<run_id>", ...],  # most-recent first, capped
          "skips_so_far" / "last_skip_at" / "skips": [...],   # concurrency gate
          "deferred_since" / "deferred_behind_run_id",       # queue policy
          "last_run": {"run_id", "status", "failed", "failure_reason",
                       "held_reason", "error", ...} | absent
        }

    Drives the schedule editor's status line ("fired 47 times · last
    22h ago: failed — <reason> · skipped 1 slot · next in 2h").
    ``last_run`` is resolved here from the newest run in ``run_ids`` that
    still exists, so the editor can say WHY the last fire failed without
    fetching run records.  Otherwise read-only; the scheduler owns writes
    via its internal `_write_state` path.
    """
    storage = _get_storage(project_id)
    if not storage.get(card_id):
        raise HTTPException(status_code=404, detail="Task card not found")
    # Lazy-import the scheduler so this endpoint stays cheap when the
    # caller is just listing cards (and to avoid pulling croniter at
    # module load).
    from ..agents.task_scheduler import _read_state
    state = _read_state(project_id)
    rec = state.get(card_id) or {}
    if rec.get("run_ids"):
        try:
            from ..utils.task_run_read import last_run_summary
            last = last_run_summary(TaskRunStorage(get_project_dir(project_id)),
                                    list(rec.get("run_ids") or []))
            if last is not None:
                rec = {**rec, "last_run": last}
        except Exception as e:  # noqa: BLE001 — enrichment must not break the read
            logger.warning(f"schedule-state: last_run enrichment failed: {e}")
    from ..agents.schedule_registry import get_registration
    reg = get_registration(project_id, card_id)
    return {**rec, "registered": reg is not None,
            "enabled": reg.enabled if reg is not None else None}
