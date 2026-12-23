"""
Consent API (design/consent-runtime.md step 3).

    POST /api/consent/{request_id}          answer an open tool-consent request
    GET  /api/consent/open?conversation_id= open requests for a conversation
    GET  /api/consent/{request_id}          one record (for a panel to refresh)
    GET  /api/consent/grants[?conversation_id=]  standing grants (design/scope-consent.md D4)
    DELETE /api/consent/grants/{grant_id}   revoke one standing grant

``request_id`` is ``conv:{conversation_id}:{tool_call_id}`` for chat tool
consents.  Task-run Ask blocks keep their existing endpoint
(``POST /task-runs/{run}/ask/{block}``), which writes through the same
ledger semantics via TaskRunStorage; both surfaces are first-answer-wins.

First answer wins is reported, not errored: a double click or two windows
answering at once both succeed from the caller's point of view, and the
response carries the answer that actually landed.

Every handler here awaits nothing, so each is plain ``def``: Starlette runs
it on its worker threadpool instead of doing consent-store file I/O ON the
event loop (see tests/test_consent_api_not_event_loop_blocking.py).  Since
handlers may now run concurrently, ``answer_consent`` holds ``_answer_lock``
across its read-check-write so first-answer-wins still holds.
"""

import threading
from typing import Any, Dict, List, Optional

from fastapi import APIRouter, HTTPException, Query
from pydantic import BaseModel, Field

from app.utils import consent_gate
from app.utils.logging_utils import get_mode_aware_logger

logger = get_mode_aware_logger(__name__)

router = APIRouter(prefix="/api/consent", tags=["consent"])

# Serialises answer_consent's get -> check -> record_answer on the file store,
# which is not atomic on its own.  On the event loop that sequence was
# implicitly serialised; on the threadpool it is not.
_answer_lock = threading.Lock()


class ConsentAnswer(BaseModel):
    decision: str = Field(..., description="approve | reject")
    scope: str = Field("once", description="once | conversation | project")
    answer: str = ""
    answered_by: str = ""
    edits: Dict[str, str] = Field(
        default_factory=dict,
        description="Argument values the human rewrote before approving; only "
                    "keys the request lists in payload.editable are accepted.",
    )
    path_scope: Optional[str] = Field(
        None,
        description="The scope-ladder rung approved at (design/scope-consent.md D1): a "
                    "project-relative directory, \"\" for the whole project, or omitted "
                    "for the exact files shown.  Ignored on a reject.",
    )
    verb: Optional[str] = Field(
        None,
        description="What the approval is kept for at that rung (design/scope-consent.md "
                    "D5): one of the verb ids the rung offered (\"create\" | \"write\").  "
                    "Omitted or not offered means the rung's first (narrowest) verb.  "
                    "Ignored on a reject.",
    )


def _validated_edits(rec, body: ConsentAnswer) -> Dict[str, str]:
    """Edits to store with an approval.  A reject carries none."""
    if body.decision != "approve" or not body.edits:
        return {}
    allowed = set((rec.payload or {}).get("editable") or [])
    bad = sorted(k for k in body.edits if k not in allowed)
    if bad:
        raise HTTPException(status_code=422,
                            detail=f"not editable for this request: {', '.join(bad)}")
    long = sorted(k for k, v in body.edits.items() if len(v) > consent_gate.EDIT_MAX_CHARS)
    if long:
        raise HTTPException(status_code=422,
                            detail=f"edited value too long ({consent_gate.EDIT_MAX_CHARS} "
                                   f"characters max): {', '.join(long)}")
    return dict(body.edits)


def _public(rec) -> Dict[str, Any]:
    out = rec.public()
    out["settled"] = rec.settled
    out["closed"] = rec.closed
    out["answer"] = rec.answer
    return out


@router.get("/open")
def list_open_consents(conversation_id: str = Query(...)) -> List[Dict[str, Any]]:
    """Open (unanswered) consent requests for a conversation.

    The reconnect handshake calls this so a consent whose ``consent_opened``
    frame has rolled out of the relay buffer is still rendered.
    """
    try:
        return [_public(r) for r in consent_gate.ledger().open_for(conversation_id)]
    except Exception as exc:  # noqa: BLE001
        logger.warning(f"consent open_for failed: {exc}")
        return []


def _grant_root() -> Optional[str]:
    """The project root whose grants this API lists: the gate's own resolution."""
    return consent_gate._grant_root(None)


@router.get("/grants")
def list_grants(conversation_id: Optional[str] = Query(None)) -> List[Dict[str, Any]]:
    """Standing grants visible to a conversation: its own plus the project's.

    Without ``conversation_id`` only project grants are listed.  Declared
    before the ``{request_id:path}`` routes, which would otherwise read
    ``/grants`` as a consent lookup and 404.
    """
    try:
        return consent_gate.grants().list(conversation_id, _grant_root())
    except Exception as exc:  # noqa: BLE001
        logger.warning(f"consent grants list failed: {exc}")
        return []


@router.delete("/grants/{grant_id}")
def revoke_grant(grant_id: str) -> Dict[str, Any]:
    """Revoke one standing grant.  The next call it covered asks again."""
    if not consent_gate.grants().revoke(grant_id, _grant_root()):
        raise HTTPException(status_code=404, detail="No such grant")
    return {"revoked": grant_id}


@router.get("/{request_id:path}")
def get_consent(request_id: str) -> Dict[str, Any]:
    rec = consent_gate.ledger().get(request_id)
    if rec is None:
        raise HTTPException(status_code=404, detail="No such consent request")
    return _public(rec)


@router.post("/{request_id:path}")
def answer_consent(request_id: str, body: ConsentAnswer) -> Dict[str, Any]:
    if body.decision not in ("approve", "reject"):
        raise HTTPException(status_code=422, detail="decision must be 'approve' or 'reject'")
    if body.scope not in consent_gate.SCOPES:
        raise HTTPException(
            status_code=422,
            detail=f"scope must be one of {list(consent_gate.SCOPES)}",
        )
    with _answer_lock:
        led = consent_gate.ledger()
        rec = led.get(request_id)
        if rec is None:
            raise HTTPException(status_code=404, detail="No such consent request")
        if rec.closed and not rec.settled:
            # Closed without an answer: the waiting turn was cancelled or the
            # request expired.  Nothing is listening for this answer.
            raise HTTPException(
                status_code=409,
                detail="This request is no longer waiting for an answer",
            )
        edits = _validated_edits(rec, body)
        settled = led.record_answer(
            request_id, body.decision, scope=body.scope,
            answer=body.answer, answered_by=body.answered_by,
            edits=edits, path_scope=body.path_scope, verb=body.verb,
        )
        if settled is None:
            raise HTTPException(status_code=404, detail="No such consent request")
        return _public(settled)
