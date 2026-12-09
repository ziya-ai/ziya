"""chat_supervise: put a tree of spawned conversations under the spawn
supervisor, or list the trees it is supervising.

Thin wrapper over app/utils/spawn_supervisor.py
(design/spawn-supervisor.md).
"""
from __future__ import annotations

from typing import Any, Dict, List, Optional

from pydantic import BaseModel, Field

from app.mcp.tools.base import BaseMCPTool
from app.mcp.tools.chat_history_tools import _resolve_scope


class ChatSuperviseInput(BaseModel):
    action: Optional[str] = Field("status", description=(
        "'status' (default): the supervised trees, each child's state, how "
        "many times it was restarted or reminded, and what failed.  "
        "'adopt': supervise an existing tree of spawned conversations that "
        "is not supervised (one started before supervision existed, or "
        "with report=false, or one whose supervision ended).  Its children "
        "are then restarted or reminded until each has reported to its "
        "parent, and each parent is resumed when its children have settled.  "
        "This starts turns.  Any conversation of the tree names it, a handoff "
        "continuation of one included: the continuation then takes the place "
        "of the conversation it continues.  "
        "'replace': the conversation named by replacement_id takes the "
        "place of chat_id in its supervised tree.  From then on it is the "
        "one its parent waits on, the one restarted or reminded, the one "
        "whose report counts, and the one chat_id's own children report "
        "to.  Use it when a conversation cannot go on and another (a "
        "handoff continuation, a fork, a conversation it started) is to "
        "finish its assignment.  "
        "'retry': re-arm the children of a tree that were given up on "
        "(failed after their restarts, during an outage or otherwise), in "
        "place, keeping their transcripts: their restart budget starts "
        "again, a parent that was already resumed without them waits on "
        "them again, and the next pass restarts them.  chat_id names the "
        "tree (any conversation of it) or one failed node; node_ids "
        "narrows it to those nodes.  "
        "'retire': stop the turn of a child in the caller's tree and "
        "settle it as not delivering, so its parent is resumed without "
        "it and it is never restarted.  Use it for a duplicate or a "
        "child whose work is no longer wanted.  "
        "'stop_children': stop EVERY conversation under chat_id, at any "
        "depth, for good: running turns are cancelled, queued children are "
        "never started, and none is restarted.  chat_id is then resumed "
        "with a notice of what was stopped.  "
        "'pause_children': hold every conversation under chat_id, at any "
        "depth: running turns are cut off, queued children are not "
        "started, and nothing is restarted or reminded until "
        "'resume_children' lifts the hold; each turn that was cut off is "
        "then carried on from its record with no restart counted.  chat_id "
        "itself keeps waiting.  Use these three only when the user asks.  "
        "'resume': the user says an outage is over (credentials renewed).  "
        "The credentials are checked; if valid, every conversation of the "
        "tree waiting on an outage probe is restarted by the next pass "
        "instead of at its own probe time; if not, nothing changes and "
        "the answer says so.  Without chat_id, every tree."))
    chat_id: Optional[str] = Field(None, description=(
        "Any conversation in the tree; 'current' or omitted for this one.  "
        "With action='status' and no chat_id, every tree is listed.  With "
        "action='replace', the conversation being replaced.  With "
        "action='retire', the child to stop.  With 'stop_children', "
        "'pause_children' and 'resume_children', the conversation whose "
        "children are meant (the parent, not a child)."))
    replacement_id: Optional[str] = Field(None, description=(
        "With action='replace': the conversation that takes over, in the "
        "same project; 'current' for this one (then chat_id names the "
        "conversation it takes over from)."))
    node_ids: Optional[List[str]] = Field(None, description=(
        "With action='retry': only these failed nodes.  Omit for every "
        "failed node of the tree."))
    compact: Optional[bool] = Field(False, description=(
        "With action='status': one summary per tree (counts by state, the "
        "failed nodes with their reasons, the current outage if any) "
        "instead of one entry per child.  Use it on a large tree."))


class ChatSuperviseTool(BaseMCPTool):
    name: str = "chat_supervise"
    description: str = (
        "Inspect or start supervision of a tree of child conversations "
        "made with chat_spawn.  A tree started with report=true is "
        "supervised already: a child that fails or goes quiet is restarted "
        "or reminded, and its parent is resumed when every child has "
        "reported or been given up on.  Use action='status' to see where a "
        "tree stands, and action='adopt' when the user asks for a stalled "
        "or unsupervised tree to be finished, and action='replace' to "
        "hand a conversation's place in the tree (being waited on, being "
        "reminded, reporting to its parent) to another conversation.  "
        "action='retry' re-arms nodes the supervisor gave up on; "
        "action='retire' stops a child and settles it so its parent "
        "goes on without it; action='stop_children' stops every child "
        "under a conversation, and 'pause_children' / 'resume_children' "
        "hold and release them; action='resume' restarts the nodes waiting "
        "out an outage once the credentials check as valid."
    )
    InputSchema = ChatSuperviseInput

    async def execute(self, **kwargs) -> Dict[str, Any]:
        from app.utils import spawn_supervisor
        kwargs.pop("conversation_id", None)
        given = (kwargs.get("chat_id") or "").strip()
        current = _resolve_scope().get("conversation_id") or ""
        chat_id = given
        if not chat_id or chat_id == "current":
            chat_id = current
        action = (kwargs.get("action") or "status").strip().lower()
        if action == "status":
            return {"trees": spawn_supervisor.status(
                chat_id if given else None, compact=bool(kwargs.get("compact")))}
        if action == "replace":
            new_id = (kwargs.get("replacement_id") or "").strip()
            if new_id == "current":
                new_id = current
            if not chat_id or not new_id:
                return {"error": True, "message": (
                    "action='replace' needs replacement_id (and a chat_id to replace).")}
            try:
                return await spawn_supervisor.replace(chat_id, new_id, caller=current or None)
            except spawn_supervisor.ReplaceError as e:
                return {"error": True, "message": str(e)}
        if action == "retry":
            if not chat_id:
                return {"error": True, "message": "action='retry' needs a chat_id."}
            try:
                return await spawn_supervisor.retry(
                    chat_id, kwargs.get("node_ids") or None, caller=current or None)
            except spawn_supervisor.RetryError as e:
                return {"error": True, "message": str(e)}
        if action == "retire":
            try:
                return await spawn_supervisor.retire(chat_id, caller=current or None)
            except spawn_supervisor.RetireError as e:
                return {"error": True, "message": str(e)}
        if action in ("stop_children", "pause_children", "resume_children"):
            if not chat_id:
                return {"error": True, "message": f"action='{action}' needs a chat_id."}
            try:
                return await getattr(spawn_supervisor, action)(chat_id, caller=current or None)
            except spawn_supervisor.ChildrenError as e:
                return {"error": True, "message": str(e)}
        if action == "resume":
            try:
                return await spawn_supervisor.resume_outage(
                    chat_id if given else None, caller=current or None)
            except spawn_supervisor.ResumeError as e:
                return {"error": True, "message": str(e)}
        if action != "adopt":
            return {"error": True, "message": (
                "action must be 'status', 'adopt', 'replace', 'retry', 'retire', "
                "'resume', 'stop_children', 'pause_children' or 'resume_children'.")}
        if not chat_id:
            return {"error": True, "message": "No conversation to adopt."}
        try:
            return await spawn_supervisor.adopt(chat_id)
        except spawn_supervisor.AdoptError as e:
            return {"error": True, "message": str(e)}


__all__ = ["ChatSuperviseTool"]
