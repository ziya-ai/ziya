"""Context recovery API (design/context-overflow-recovery.md, step 4).

    POST /api/context-recovery/{hold_id}            answer a held turn
    GET  /api/context-recovery/open?conversation_id= the open hold, if any

A turn refused mid-way as larger than the context window is held open by
app/utils/overflow_hold.py while the person chooses on the recovery card.
The answer is cut down to what the card offered before it is applied.
"""
from typing import Any, Dict, List, Optional

from fastapi import APIRouter, HTTPException, Query
from pydantic import BaseModel, Field

from app.utils import overflow_hold

router = APIRouter(prefix="/api/context-recovery", tags=["context-recovery"])


class RecoveryAnswer(BaseModel):
    action: str = Field(..., description="resume | handoff | dismiss")
    muteTurns: List[int] = Field(default_factory=list)
    removeFiles: List[str] = Field(default_factory=list)
    removeAutoFiles: bool = False


def _public(hold: overflow_hold.Hold) -> Dict[str, Any]:
    return {"hold_id": hold.id, "conversation_id": hold.conversation_id,
            "recovery": hold.record, "opened_at": hold.opened_at}


@router.get("/open")
def open_hold(conversation_id: str = Query(...)) -> Dict[str, Optional[Dict[str, Any]]]:
    hold = overflow_hold.open_for(conversation_id)
    return {"hold": _public(hold) if hold else None}


@router.post("/{hold_id}")
def answer_hold(hold_id: str, body: RecoveryAnswer) -> Dict[str, Any]:
    hold = overflow_hold.get(hold_id)
    if hold is None:
        raise HTTPException(status_code=404, detail="No such held turn")
    try:
        choices = overflow_hold.answer(hold_id, body.model_dump())
    except ValueError as e:
        raise HTTPException(status_code=422, detail=str(e))
    if choices is None:
        # Closed (Stop, a typed message, timeout) or already answered.
        raise HTTPException(
            status_code=409, detail="This turn is no longer waiting for an answer")
    return choices
