"""chat_spawn: start child conversations under the current one.

Thin wrapper over app/utils/chat_spawn.py
(design/model-spawned-subthreads.md).  Each child is an ordinary
conversation: a fork (or, for a large parent, a handoff-style record) with
the instruction as its user message and a turn the server starts.
"""
from __future__ import annotations

from typing import Any, Dict, List, Optional

from pydantic import BaseModel, Field

from app.mcp.tools.base import BaseMCPTool
from app.mcp.tools.chat_history_tools import _resolve_scope
from app.utils.chat_spawn import MAX_ITEMS, ChatSpawnError, spawn_children


class ChatSpawnItem(BaseModel):
    title: str = Field(..., description="Title of the child conversation.")
    instruction: str = Field(..., description=(
        "What the child is to do, written as the user would type it into "
        "that conversation.  It becomes the child's first new message and "
        "is answered straight away."))
    context: Optional[str] = Field("auto", description=(
        "'auto' (default): a copy of this conversation's transcript when it "
        "is small, a handoff document plus a link back when it is large.  "
        "'full' forces the copy; 'handoff' forces the document."))
    files: Optional[List[str]] = Field(None, description=(
        "Project files this child needs in its context from the start "
        "(up to 50 paths).  It also gets the files the user selected here.  "
        "Files you added or this conversation wrote are NOT copied as "
        "content: the child sees them as one-line handles and reads what "
        "it needs.  Name here the ones a child must have, per child, "
        "instead of expecting every child to carry them all."))
    model: Optional[str] = Field(None, description=(
        "Model alias for this child.  Default: this conversation's model."))
    priority: Optional[str] = Field("normal", description=(
        "'high', 'normal' (default) or 'low'.  Matters only when more "
        "children are asked for than may run at once under this "
        "conversation's lineage: queued children start highest priority "
        "first, then in the order they were asked for.  It never stops a "
        "running turn.  Use 'high' for an avenue the others depend on or "
        "the one most likely to settle the question, 'low' for speculative "
        "ones.  Marking every child 'high' is the same as marking none."))


class ChatSpawnInput(BaseModel):
    items: List[ChatSpawnItem] = Field(..., description=(
        f"One child conversation per item (1 to {MAX_ITEMS})."))
    handoff_document: Optional[str] = Field(None, description=(
        "Background shared by every child that starts from a handoff "
        "document: objective, state, decisions, references.  Needed only "
        "when this conversation is large and has no handoff draft; the "
        "call says so if it is missing.  A child's own task goes in its "
        "instruction, not here."))
    report: Optional[bool] = Field(False, description=(
        "true when YOU need the children's findings.  Each child is then "
        "told to post its findings into this conversation when it "
        "finishes, and you are resumed here, in a new turn, when all of "
        "them have finished (with a count of who reported; a child that "
        "fails or goes quiet is restarted or reminded for you, and one "
        "that still does not deliver is listed).  false (default): the children are for "
        "the user to follow; nothing is posted back."))


class ChatSpawnTool(BaseMCPTool):
    name: str = "chat_spawn"
    description: str = (
        "Start several child conversations under this one, all at once, "
        "each pursuing its own instruction.  Each child is an ordinary "
        "conversation, the same as if the user had forked this one and sent "
        "the instruction: it starts working immediately, appears under this "
        "conversation in the sidebar, and the user opens it to read, "
        "continue, fork or hand off.  A child keeps this conversation's "
        "context, which makes children the general-purpose way to research "
        "several avenues at once.  This call does not wait.  When you need "
        "the children's findings, pass report=true: each child posts its "
        "findings into this conversation when it finishes, and you are "
        "resumed here when all of them have finished.  After the call, "
        "say you are waiting for them and end the turn.  Use a Task Card "
        "(task_card_stage) instead for work with a fixed structure: one "
        "step repeated over many items, set stages, structured parallelism "
        "or branching in small isolated contexts.  Returns each child's "
        "conversationId and link; list the links in your reply."
    )
    InputSchema = ChatSpawnInput

    async def execute(self, **kwargs) -> Dict[str, Any]:
        kwargs.pop("conversation_id", None)
        scope = _resolve_scope()
        items = [i.model_dump() if isinstance(i, BaseModel) else i
                 for i in (kwargs.get("items") or [])]
        try:
            return await spawn_children(
                scope.get("conversation_id"), items, kwargs.get("handoff_document"),
                report=bool(kwargs.get("report")))
        except ChatSpawnError as e:
            return {"error": True, "message": str(e)}


__all__ = ["ChatSpawnTool"]
